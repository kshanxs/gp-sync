"""Files on disk: hashes, thumbnails (made here or fetched from Google), previews, file details and the file list."""

import collections
import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import sys
import threading
from pathlib import Path

import config
import media
from config import EXTS, MAX_ATTEMPTS, MEDIA, THUMB_EXTS, VIDEO_EXTS, ext, rel, top_folder
from date_fixes import IDLE_PHASES, dates_some, undated_paths
from google_accounts import accounts, folder_map
from settings import get_settings
from snap_memories import SNAP_THUMB_WIDTH, _small_thumb_path
from stats import like
from store import background_work, log, q, sq, state, wake


def hash_some(limit=20):
    """Fingerprint up to `limit` uploaded files that have no SHA-1 yet. Returns how many were done."""
    rows = q(
        "SELECT path, size, mtime FROM files WHERE sha1 IS NULL AND status IN ('uploaded','exists') LIMIT ?",
        (limit,),
    )
    for path, size, mtime in rows:
        if state["phase"] not in IDLE_PHASES:
            break
        try:
            fst = os.stat(path)
            # Changed files get a fresh fingerprint when they are uploaded again.
            changed = fst.st_size != size or fst.st_mtime != mtime
            digest = "" if changed else media.sha1_file(path).hex()
        except OSError:
            digest = ""  # gone: mark so we don't retry forever
        q("UPDATE files SET sha1=? WHERE path=? AND sha1 IS NULL", (digest, path))
    return len(rows)


_thumbs_checked = set()  # files whose thumbnail exists (or can't be made), this run


def thumb_some(limit=12):
    """Make missing photo thumbnails ahead of time, so the Library scrolls without waiting.

    Returns how many were made."""
    made = 0
    for (path,) in q("SELECT path FROM files WHERE status IN ('uploaded','exists') ORDER BY updated DESC"):
        if path in _thumbs_checked or ext(path) not in THUMB_EXTS:
            continue
        if made >= limit or state["phase"] not in IDLE_PHASES:
            break
        name = rel(path)
        try:
            p = safe_media_path(name)
            if p and not media.thumb_path(config.THUMBS, str(p), p.stat().st_mtime).exists():
                thumbnail(name)
                made += 1
        except Exception as e:
            print(f"Thumbnail failed for {name}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        _thumbs_checked.add(path)
    if made:
        media.release_memory()
    return made


def hasher():
    """When idle: make missing thumbnails, and fingerprint older uploads that have none yet so the
    duplicate finder sees them. Runs at low priority and backs off when there is nothing to do."""
    with contextlib.suppress(OSError, AttributeError):
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)  # this thread only
    while True:
        busy = state["phase"] not in IDLE_PHASES  # check again soon
        try:
            if not busy:
                busy = thumb_some() > 0
                busy = dates_some() > 0 or busy
                if get_settings()["hash_existing"]:
                    busy = hash_some() > 0 or busy
        except Exception as e:
            print(f"Hasher: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        background_work.wait(20 if busy else 600)
        background_work.clear()


def duplicates(limit=200):
    rows = q(
        """SELECT sha1, COUNT(*), MAX(size), GROUP_CONCAT(path, char(10)) FROM files
           WHERE sha1 IS NOT NULL AND sha1 != '' GROUP BY sha1 HAVING COUNT(*) > 1
           ORDER BY MAX(size) * (COUNT(*) - 1) DESC LIMIT ?""",
        (limit,),
    )
    groups = [
        {"sha1": h, "count": n, "size": size, "wasted": size * (n - 1), "files": [rel(p) for p in paths.split("\n")]}
        for h, n, size, paths in rows
    ]
    hashed, total = q(
        "SELECT SUM(sha1 IS NOT NULL AND sha1 != ''), COUNT(*) FROM files WHERE status IN ('uploaded','exists')"
    )[0]
    return {"groups": groups, "wasted": sum(g["wasted"] for g in groups), "hashed": hashed or 0, "total": total}


def safe_media_path(name):
    """Resolve a dashboard file name to a real path inside the media folder, or None."""
    try:
        p = (MEDIA / name).resolve()
        root = MEDIA.resolve()
    except (OSError, ValueError):
        return None
    if root not in p.parents or not p.is_file() or ext(p.name) not in EXTS:
        return None
    return p


def thumbnail(name, size=media.THUMB_SIZE):
    """Path of a cached WebP thumbnail for a media file, made on first request. `size`: the usual
    one, or media.THUMB_BIG for dense screens and big tiles."""
    p = safe_media_path(name)
    if not p:
        return None
    big = size > media.THUMB_SIZE
    mtime = p.stat().st_mtime
    target = media.thumb_path(config.THUMBS, str(p), f"{mtime}-{size}" if big else mtime)
    if target.exists():
        return target
    quality = 78 if big else 72
    if ext(p.name) in THUMB_EXTS:
        return media.make_thumbnail(p, target, size, quality)
    poster = q("SELECT poster FROM snap_items WHERE path=? AND poster IS NOT NULL", (str(p),))
    if poster and os.path.isfile(poster[0][0]):  # a Snapchat memory's first frame
        return media.make_thumbnail(poster[0][0], target, size, quality)
    if ext(p.name) in VIDEO_EXTS:  # a frame of the video itself, uploaded or not
        try:
            return media.video_thumbnail(p, target, size, quality)
        except Exception as e:
            print(f"Video thumbnail for {name}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    # Else Google's thumbnail of the uploaded copy.
    row = q("SELECT media_key, account FROM files WHERE path=? AND media_key IS NOT NULL", (str(MEDIA / name),))
    accs = dict(accounts())
    if row and row[0][1] in accs:
        from gpmc.api import Api

        data = Api(accs[row[0][1]]).get_thumbnail(row[0][0], width=size)
        return media.save_bytes(data, target, size)
    return None


def _gthumb_paths(name):
    """Where an item's Google thumbnail is kept: the usual size and the sharp one."""
    base = config.THUMBS / "google" / hashlib.sha1(name.encode()).hexdigest()
    return Path(f"{base}.webp"), Path(f"{base}-{media.THUMB_BIG}.webp")


_gthumb_locks = collections.defaultdict(threading.Lock)  # one fetch per item at a time


def google_thumb(name, size=media.THUMB_SIZE):
    """Thumbnail of an item that is only in Google (for the storage page). Google is asked once, for
    the sharp size, and the usual size is made from it: each trip takes a second or two."""
    account, _, key = name.partition("\n")
    auth = dict(accounts()).get(account)
    if not auth or not re.fullmatch(r"[\w-]+", key):
        return None
    small, big = _gthumb_paths(name)
    target = big if size > media.THUMB_SIZE else small
    if target.exists():
        return target
    if len(_gthumb_locks) > 5000:  # forget the locks of items done long ago
        _gthumb_locks.clear()
    with _gthumb_locks[name]:
        if target.exists():  # another request just made it
            return target
        if not big.exists():
            from gpmc.api import Api

            data = Api(auth).get_thumbnail(key, width=media.THUMB_BIG)
            media.save_bytes(data, big, media.THUMB_BIG)
        if not small.exists():
            media.make_thumbnail(big, small)
    return target


_warm_pool = concurrent.futures.ThreadPoolExecutor(6, thread_name_prefix="thumbs")
_warming = set()


def warm_google_thumbs(account, keys, wait=False):
    """Fetch the thumbnails of these items in the background, the ones not here yet."""
    futures = []
    for key in keys:
        name = f"{account}\n{key}"
        if name in _warming or all(p.exists() for p in _gthumb_paths(name)):
            continue
        _warming.add(name)

        def run(n=name):
            try:
                google_thumb(n, media.THUMB_BIG)
            except Exception as e:
                print(f"Thumbnail for {n.partition(chr(10))[2]}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            finally:
                _warming.discard(n)
                media.release_memory()

        futures.append(_warm_pool.submit(run))
    if wait:
        concurrent.futures.wait(futures)
    return len(futures)


def google_thumb_small(name):
    """A small thumbnail of an item in Google (Snapchat page rows): the one the Snapchat search
    already fetched to compare pictures, else a small one from Google (quicker than the full size)."""
    account, _, key = name.partition("\n")
    auth = dict(accounts()).get(account)
    if not auth or not re.fullmatch(r"[\w-]+", key):
        return None
    target = _small_thumb_path(account, key)
    if target.exists():
        return target
    big = config.THUMBS / "google" / f"{hashlib.sha1(name.encode()).hexdigest()}.webp"
    if big.exists():
        return big
    from gpmc.api import Api

    return media.save_bytes(Api(auth).get_thumbnail(key, width=SNAP_THUMB_WIDTH), target)


PREVIEW_SIZE = 1600


def preview(name):
    """A large WebP of a photo for the viewer (cached like thumbnails), or None."""
    p = safe_media_path(name)
    if not p or ext(p.name) not in THUMB_EXTS:
        return None
    target = media.thumb_path(config.THUMBS, str(p), f"{p.stat().st_mtime}-{PREVIEW_SIZE}")
    return target if target.exists() else media.make_thumbnail(p, target, PREVIEW_SIZE, 82)


def file_info(name):
    """Everything known about one file: on disk, in the upload state and in recent activity."""
    p = safe_media_path(name)
    full = str(MEDIA / name)
    row = q("SELECT size, status, media_key, account, updated, error, attempts, sha1 FROM files WHERE path=?", (full,))
    size, status, key, account, updated, error, attempts, sha1 = row[0] if row else (None,) * 8
    st = p.stat() if p else None
    timing = sq("SELECT time, ms, result FROM uploads WHERE name=? ORDER BY time DESC LIMIT 1", (name,))
    events = sq("SELECT time, kind, text FROM events WHERE name=? ORDER BY time DESC LIMIT 20", (name,))
    return {
        "name": name,
        "exists": bool(p),
        "kind": "video" if ext(name) in VIDEO_EXTS else "photo",
        "size": st.st_size if st else size,
        "modified": st.st_mtime if st else None,
        "status": status or ("waiting" if p else "missing"),
        "account": account or folder_map().get(top_folder(full), ""),
        "updated": updated,
        "error": error or "",
        "attempts": attempts or 0,
        "max_attempts": MAX_ATTEMPTS,
        "sha1": sha1 or "",
        "google_url": f"https://photos.google.com/photo/{key}" if key else "",
        "upload_ms": timing[0][1] if timing else None,
        "history": [{"time": t, "kind": k, "text": x} for t, k, x in events],
        "previewable": ext(name) in THUMB_EXTS,
        "playable": ext(name) in ("mp4", "m4v", "mov", "webm"),
    }


def retry_file(name):
    """Try one failed file again at the next scan."""
    n = q("UPDATE files SET attempts=0 WHERE path=? AND status='failed' RETURNING path", (str(MEDIA / name),))
    if n:
        log(f"Retrying {name}", "info", name)
        wake.set()
    return bool(n)


def list_files(query="", status="all", folder="", sort="new", limit=60, offset=0):
    where, args = [], []
    if query:
        where.append("path LIKE ? ESCAPE '\\'")
        args.append(f"%{like(query)}%")
    if status in ("uploaded", "exists", "failed"):
        where.append("status=?")
        args.append(status)
    undated = undated_paths()
    if status == "undated":  # no date of their own
        where.append("path IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(sorted(undated)))
    if folder:
        where.append("path LIKE ? ESCAPE '\\'")
        args.append(f"{like(f'{MEDIA}/{folder}/')}%")
    order = {"new": "updated DESC", "old": "updated ASC", "name": "path ASC", "size": "size DESC"}.get(
        sort, "updated DESC"
    )
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    total = q(f"SELECT COUNT(*) FROM files {sql_where}", args)[0][0]
    rows = q(
        f"""SELECT path, size, status, media_key, account, updated, error, attempts, mtime FROM files {sql_where}
            ORDER BY {order} LIMIT ? OFFSET ?""",
        (*args, int(limit), int(offset)),
    )
    items = [
        {
            "name": rel(p),
            "size": size,
            "status": s,
            "kind": "video" if ext(p) in VIDEO_EXTS else "photo",
            "account": acc,
            "updated": t,
            "error": err,
            "attempts": att,
            "google_url": f"https://photos.google.com/photo/{key}" if key else "",
            "mtime": int(mt or 0),
            "undated": p in undated,
        }
        for p, size, s, key, acc, t, err, att, mt in rows
    ]
    return {"total": total, "items": items}
