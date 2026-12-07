"""Uploads from phones: files sent to the Upload page, saved into the upload folder."""

import contextlib
import hashlib
import os
import re
import shutil
import sqlite3
import sys
import threading
import time

import config
import media
from config import (
    BACKEND_VERSION,
    EXTS,
    HOST_NAME,
    INTERVAL,
    MAX_UPLOAD,
    MEDIA,
    STARTED,
    UPLOAD_OWNER,
    VERSION,
    ext,
    rel,
)
from google_accounts import folder_map, list_top_folders
from settings import get_settings
from stats import CHUNKS
from store import STATS_ENGINE, _dist_version, log, q, upload_lock, wake


def fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n} B"


def upload_folders():
    """Named folders inside the upload folder (not the year folders)."""
    try:
        return sorted(
            e.name
            for e in os.scandir(config.UPLOAD_DIR)
            if e.is_dir() and not e.name.startswith(".") and not re.fullmatch(r"\d{4}", e.name)
        )
    except OSError:
        return []


def upload_folder_name():
    """Where the Upload page's files show up among the backed-up folders (e.g. Photos/Uploads), or ""."""
    if str(config.UPLOAD_DIR).startswith(str(MEDIA) + os.sep):
        return rel(config.UPLOAD_DIR)
    # Mounted separately (as on Umbrel): find the same folder inside the media folders.
    with contextlib.suppress(OSError):
        for top in list_top_folders():
            candidate = MEDIA / top / config.UPLOAD_DIR.name
            if candidate.is_dir() and os.path.samefile(candidate, config.UPLOAD_DIR):
                return f"{top}/{config.UPLOAD_DIR.name}"
    return ""


def upload_info():
    ready = config.UPLOAD_DIR.is_dir() and os.access(config.UPLOAD_DIR, os.W_OK)
    free = shutil.disk_usage(config.UPLOAD_DIR).free if ready else 0
    shown = upload_folder_name()
    synced = bool(shown) and any(shown.split("/")[0] == top and acc for top, acc in folder_map().items())
    return {
        "ready": ready,
        "folder": shown,
        "free": free,
        "max_bytes": MAX_UPLOAD,
        "synced": synced,
        "folders": upload_folders() if ready else [],
        "chunk_bytes": 8 * 1024**2,
    }


def clean_name(name):
    name = str(name).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable() and c not in '<>:"|?*').strip(" .")
    return name[-180:]


def _owned(path):
    with contextlib.suppress(OSError):  # not root, or a file system without owners
        os.chown(path, *UPLOAD_OWNER)


UPLOAD_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")


def _when(mtime_ms):
    try:
        when = float(mtime_ms) / 1000 if mtime_ms else time.time()
        time.gmtime(when)
        return when
    except (TypeError, ValueError, OverflowError, OSError):
        return time.time()


def _upload_folder(when, folder=""):
    """UPLOAD_DIR/<folder>/ if the user named one, else UPLOAD_DIR/<year>/<month>/."""
    folder = clean_name(folder)
    if folder:
        parts = [folder]
    else:
        local = time.gmtime(when + get_settings()["tz_offset_min"] * 60)
        parts = [time.strftime("%Y", local), time.strftime("%m", local)]
    d = config.UPLOAD_DIR
    for part in parts:
        d = d / part
        if not d.exists():
            d.mkdir(exist_ok=True)
            _owned(d)
    return d


def _copy(stream, f, length, digest=None):
    left = length
    while left:
        chunk = stream.read(min(left, 1024 * 1024))
        if not chunk:
            raise ConnectionError("upload cut off")
        if digest:
            digest.update(chunk)
        f.write(chunk)
        left -= len(chunk)


def _check_upload(name, total):
    if not name or ext(name) not in EXTS:
        return 400, {"ok": False, "error": "Only photos and videos can be uploaded"}
    if not 0 < total <= MAX_UPLOAD:
        return 400, {"ok": False, "error": "Empty or too large"}
    info = upload_info()
    if not info["ready"]:
        return 503, {"ok": False, "error": "The upload folder is not available"}
    if info["free"] < total + 512 * 1024**2:
        return 507, {"ok": False, "error": f"Not enough free space on {HOST_NAME}"}
    return None


def chunk_offset(upload_id):
    """Bytes already received for a resumable upload (0 if none)."""
    if not UPLOAD_ID.fullmatch(upload_id or ""):
        return 0
    part = config.UPLOAD_DIR / CHUNKS / f"{upload_id}.part"
    return part.stat().st_size if part.exists() else 0


def receive_chunk(stream, length, upload_id, offset, total, name, mtime_ms=None, folder=""):
    """One piece of a resumable upload. The last piece saves the file like receive_upload."""
    name = clean_name(name)
    if not UPLOAD_ID.fullmatch(upload_id or ""):
        return 400, {"ok": False, "error": "Bad upload id"}
    if not name or ext(name) not in EXTS:  # every piece: the last one names the saved file
        return 400, {"ok": False, "error": "Only photos and videos can be uploaded"}
    problem = _check_upload(name, total) if offset == 0 else None
    if problem:
        return problem
    if not 0 < length <= 64 * 1024**2 or offset + length > total or total > MAX_UPLOAD:
        return 400, {"ok": False, "error": "Bad piece"}
    chunks = config.UPLOAD_DIR / CHUNKS
    chunks.mkdir(exist_ok=True)
    part = chunks / f"{upload_id}.part"
    have = part.stat().st_size if part.exists() else 0
    if offset != have:  # resume from what actually arrived
        return 409, {"ok": False, "offset": have, "error": "Resume from offset"}
    with open(part, "ab") as f:
        try:
            _copy(stream, f, length)
        except BaseException:
            f.truncate(have)  # drop a half piece so the next try starts cleanly
            raise
    if have + length < total:
        return 200, {"ok": True, "offset": have + length}
    when = _when(mtime_ms)
    return _finish_upload(part, name, total, when, media.sha1_file(part).hex(), folder)


def receive_upload(stream, length, name, mtime_ms=None, folder=""):
    """Save one file sent from a phone into UPLOAD_DIR/<year>/<month>/ (or a named folder).

    Returns (http code, result)."""
    name = clean_name(name)
    problem = _check_upload(name, length)
    if problem:
        return problem
    when = _when(mtime_ms)
    target_dir = _upload_folder(when, folder)
    tmp = target_dir / f".{name}.{os.getpid()}.{threading.get_ident()}.part"  # dot files are not scanned
    digest = hashlib.sha1()
    try:
        with open(tmp, "wb") as f:
            _copy(stream, f, length, digest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return _finish_upload(tmp, name, length, when, digest.hexdigest(), folder)


def _finish_upload(tmp, name, length, when, sha1_hex, folder=""):
    """Move a fully received file into place, unless the same photo is already here."""
    try:
        target_dir = _upload_folder(when, folder)
        # Only a copy still on this server counts: one deleted here must be stored again.
        dup = next((p for (p,) in q("SELECT path FROM files WHERE sha1=?", (sha1_hex,)) if os.path.isfile(p)), None)
        if dup:
            tmp.unlink()
            return 200, {"ok": True, "duplicate": rel(dup), "name": name}
        stem, dot, suffix = name.rpartition(".")
        with upload_lock:  # two phones sending IMG_0001.jpg at once must not overwrite each other
            target, n = target_dir / name, 1
            while target.exists():
                if target.stat().st_size == length and media.sha1_file(target).hex() == sha1_hex:
                    tmp.unlink()
                    return 200, {"ok": True, "duplicate": rel(target), "name": name}
                target = target_dir / f"{stem} ({n}){dot}{suffix}"
                n += 1
            os.replace(tmp, target)
        _owned(target)
        os.utime(target, (when, when))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    saved = rel(target)
    log(f"Received {saved} from the Upload page ({fmt_bytes(length)})", "received", saved)
    wake.set()
    return 200, {"ok": True, "saved": saved, "name": name}


def about():
    packages = ("gpmc", "pyturso", "pillow", "pillow-heif", "av", "requests", "rich", "redis")
    return {
        "version": VERSION,
        "backend_version": BACKEND_VERSION,
        "host": HOST_NAME,
        "commit": os.environ.get("BUILD_COMMIT", ""),
        "built": os.environ.get("BUILD_DATE", ""),
        "python": sys.version.split()[0],
        "sqlite": sqlite3.sqlite_version,
        "stats_engine": STATS_ENGINE,
        "packages": {n: _dist_version(n) for n in packages},
        "started": STARTED,
        "uptime": time.time() - STARTED,
        "media": str(MEDIA),
        "upload_dir": str(config.UPLOAD_DIR),
        "interval_min": INTERVAL // 60,
    }
