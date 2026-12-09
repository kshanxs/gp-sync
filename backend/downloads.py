"""Getting originals back from Google (or from a local copy) with room on disk, and the lanes that run that work."""

import collections
import contextlib
import hashlib
import os
import shutil
import sys
import threading
import time
import urllib.parse

from albums import _b64_hash
from config import DATA, VIDEO_EXTS
from google_library import _digest
from phone_uploads import clean_name
from store import log, q

RECLAIM_DIR = DATA / "reclaim"


# Progress and the last error, per account: every account has a worker of its own, so one account's
# long library read or download never holds up another's.
reclaim_state = collections.defaultdict(lambda: {"current": None, "error": "", "jobs": {}})


def _download_urls(response):
    """Download links in a PhotosPrepareDownload answer, Google's original first."""
    return [u for _, u in _download_links(response)][:3]


def _original_url(response):
    """The link Google labels as the original file (not the edited one), or None."""
    return next((u for first, u in _download_links(response) if first == 0), None)


def _download_links(response):
    """(0 for Google's original link, 1 for any other, link), originals first."""
    found = []

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, (*path, str(k)))
        elif isinstance(node, list):
            for v in node:
                walk(v, path)
        elif isinstance(node, (str, bytes)):
            text = node.decode(errors="ignore") if isinstance(node, bytes) else node
            host = urllib.parse.urlparse(text).hostname or ""
            if text.startswith("https://") and (
                host.endswith(".googleusercontent.com") or host.endswith(".google.com")
            ):
                found.append((0 if path[-4:] == ("1", "5", "2", "6") else 1, text))

    walk(response, ())
    return sorted(found, key=lambda x: x[0])


_disk_lock = threading.Lock()
_disk_reserved = [0]  # bytes promised to downloads in progress (several accounts download at once)


@contextlib.contextmanager
def _disk_space(size):
    """Reserve room for one download, counting the ones already under way, or refuse."""
    need = int((size or 0) * 1.1) + 512 * 1024**2
    with _disk_lock:
        if shutil.disk_usage(DATA).free - _disk_reserved[0] < need:
            raise RuntimeError("Not enough free disk space for this file")
        _disk_reserved[0] += need
    try:
        yield
    finally:
        with _disk_lock:
            _disk_reserved[0] -= need


def _download(client, account, key, dedup, name, size, taken, folder=None, track=None, use_copy=False):
    """Download one item and prove it is Google's own copy (same SHA-1). Returns (path, the file's
    dedup key).

    The SHA-1 must be the item's dedup key, or another checksum Google lists for the same item: a
    few videos download as a copy Google changed slightly (same size, an edited date inside), and
    Google reports that copy's checksum too. `track` is the dict whose "current" shows progress."""
    track = reclaim_state[account] if track is None else track
    with _disk_space(size):
        found = _from_local(key, dedup, name, size, taken, folder or RECLAIM_DIR / account / key, track)
        if found:
            return found
        return _fetch(client, account, key, dedup, name, size, taken, folder, track, use_copy)


def _local_copies(dedup):
    """Files on this server with the item's exact SHA-1 (its dedup key), from GP Sync's own records."""
    try:
        sha1 = _digest(dedup).hex()
    except (ValueError, TypeError):
        return []
    return [p for (p,) in q("SELECT path FROM files WHERE sha1=? ORDER BY updated DESC", (sha1,))]


def _from_local(key, dedup, name, size, taken, folder, track):
    """Use a file already on this server instead of downloading it from Google: copied into the work
    folder (never moved, so the original stays exactly as it was) and checked again while copying.
    Returns (path, dedup key), or None when no file here matches byte for byte."""
    for source in _local_copies(dedup):
        try:
            if os.path.getsize(source) != size and size:
                continue  # changed since it was fingerprinted
        except OSError:
            continue
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / (clean_name(name) or f"{key}.bin")
        tmp = target.with_suffix(target.suffix + ".part")
        digest = hashlib.sha1()
        done = 0
        try:
            with open(source, "rb") as src, open(tmp, "wb") as f:
                while block := src.read(1024 * 1024):
                    f.write(block)
                    digest.update(block)
                    done += len(block)
                    track["current"] = {**(track.get("current") or {}), "key": key, "step": "local",
                                        "done": done, "total": size}  # fmt: skip
        except OSError:
            tmp.unlink(missing_ok=True)
            continue
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if _b64_hash(digest.digest()) != dedup:
            tmp.unlink(missing_ok=True)
            continue
        tmp.replace(target)
        if taken:
            os.utime(target, (taken, taken))  # only the copy's time changes, never the original's
        track["from_local"] = True
        log(f"Used the copy of {name} already on this server instead of downloading it", "local")
        return target, dedup
    return None


def _item_hashes(response, dedup):
    """The dedup key, then any other checksum Google lists for the item in a download answer."""
    found = [dedup]
    with contextlib.suppress(AttributeError, KeyError, TypeError):  # another shape: only the dedup key
        for h in (response["1"]["2"].get("13") or {}).values():
            if isinstance(h, (bytes, bytearray)) and len(h) == 20 and _b64_hash(h) not in found:
                found.append(_b64_hash(h))
    return found


COPY_SLACK = 256 * 1024  # how far Google's copy may be from the original's size: a few changed details


def _copy_usable(path, got_size, size):
    """Google's copy, when the user chose to free an item with it: complete, about the original's
    size (only details inside changed, not a smaller re-encoded file), and a photo or video that opens."""
    if not size or abs(got_size - size) > max(COPY_SLACK, size * 0.02):
        return False
    try:
        from PIL import Image

        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:
        pass
    try:
        import av

        with av.open(str(path)) as c:
            return bool(c.streams.video)
    except Exception:
        return False


def _fetch(client, account, key, dedup, name, size, taken, folder, track, use_copy=False):
    import requests

    folder = folder or RECLAIM_DIR / account / key
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (clean_name(name) or f"{key}.bin")
    tmp = target.with_suffix(target.suffix + ".part")
    headers = {"Authorization": f"Bearer {client.api.bearer_token}", "User-Agent": client.api.user_agent}
    response = client.api.get_download_urls(key)
    urls = _download_urls(response)
    if not urls:
        raise RuntimeError("Google gave no download link")
    valid = _item_hashes(response, dedup)
    original = _original_url(response)
    for url in urls:
        digest = hashlib.sha1()
        done = 0
        try:
            with requests.get(url, headers=headers, stream=True, timeout=60) as r, open(tmp, "wb") as f:
                r.raise_for_status()
                for block in r.iter_content(1024 * 1024):
                    f.write(block)
                    digest.update(block)
                    done += len(block)
                    track["current"] = {**(track.get("current") or {}), "key": key, "step": "downloading",
                                        "done": done, "total": size}  # fmt: skip
        except BaseException:
            tmp.unlink(missing_ok=True)  # a broken download would otherwise fill the disk
            raise
        got = _b64_hash(digest.digest())
        # Google's own file, or (chosen by the user) the copy from its original link, checked.
        if got in valid or (use_copy and url == original and _copy_usable(tmp, done, size)):
            tmp.replace(target)
            if taken:
                os.utime(target, (taken, taken))  # the upload uses the file time as its date
            return target, got
    tmp.unlink(missing_ok=True)
    if use_copy:
        raise RuntimeError(COPY_UNUSABLE)
    raise RuntimeError(NOT_ORIGINAL)


NOT_ORIGINAL = "Google only gives a changed copy of this item, not its original, so it stays in Google untouched"
COPY_UNUSABLE = ("Google's copy isn't complete, is much smaller than the original or doesn't open, "
                 "so it stays in Google untouched")  # fmt: skip


DOWNLOADS_DIR = DATA / "downloads"


def _keep_download(account, path, media_key, size, taken):
    """Move a freed item's downloaded copy into Downloads (per account and year), keeping its name."""
    if not path.is_file():
        return
    year = time.strftime("%Y", time.gmtime(taken)) if taken else "undated"
    folder = DOWNLOADS_DIR / account / year
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / path.name
    n = 1
    while target.exists():
        target = folder / f"{path.stem} ({n}){path.suffix}"
        n += 1
    shutil.move(str(path), target)
    kind = "video" if path.suffix.lower().lstrip(".") in VIDEO_EXTS else "photo"
    q(
        "INSERT INTO downloads (account, name, kind, size, taken, path, media_key, added) VALUES (?,?,?,?,?,?,?,?)",
        (account, target.name, kind, size, taken, str(target), media_key, time.time()),
    )


class Lanes:
    """Background work in lanes that run side by side: one thread per key (an account, or a pair of
    accounts), so one account's work never waits for another's. A lane starts when woken and stops
    after a quiet spell; whoever calls wake() keeps lanes with pending work alive."""

    def __init__(self, name, step, idle=600):
        self.name, self.step, self.idle = name, step, idle
        self.threads, self.wakes = {}, {}
        self.lock = threading.Lock()

    def wake(self, keys):
        for key in keys:
            with self.lock:  # the event is set under the lock, so a lane never stops after a wake
                ev = self.wakes.setdefault(key, threading.Event())
                lane = self.threads.get(key)
                if lane is None or not lane.is_alive():
                    lane = threading.Thread(target=self._run, args=(key,), daemon=True, name=f"{self.name} {key}")
                    self.threads[key] = lane
                    lane.start()
                ev.set()

    def nudge(self, key):
        """Wake a lane that is running, without starting one."""
        with self.lock:
            lane, ev = self.threads.get(key), self.wakes.get(key)
            if lane is not None and lane.is_alive() and ev is not None:
                ev.set()

    def _run(self, key):
        ev = self.wakes[key]
        quiet = 0
        while True:
            ev.clear()
            try:
                busy = self.step(key)
            except Exception as e:
                print(f"{self.name} ({key}): {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                busy = False
            if busy:
                quiet = 0
            elif quiet >= self.idle:
                with self.lock:
                    if not ev.is_set():
                        self.threads.pop(key, None)
                        return
            if not ev.wait(1 if busy else 60) and not busy:
                quiet += 60
