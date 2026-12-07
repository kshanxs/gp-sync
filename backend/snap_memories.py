"""Snapchat memories: find them in an export, match them to their files and send them to Google."""

import collections
import contextlib
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import cache
import config
import google_library
import media
import pace
import snapchat
from albums import _b64_hash, _refresh_requests, album_add
from config import DATA, MEDIA, THUMB_EXTS, VIDEO_EXTS, ext, rel, top_folder
from downloads import _download, _keep_download, _local_copies
from google_accounts import accounts, folder_map
from google_library import (
    _delete_in_google,
    _digest,
    _is_hash,
    _library_rows,
    _reclaim_client,
    _seconds,
    outage_kind,
    reclaim_wake,
)
from metrics import add_stats
from reclaim import _OWNED, _junk_caption, _restore_details
from settings import clean_folder, get_settings
from stats import save_upload
from store import CONN, db_lock, log, meta_get, meta_set, notify_change, q, sq, state


def _small_thumb_path(account, key):
    return config.THUMBS / "google-small" / f"{hashlib.sha1(f'{account}\n{key}'.encode()).hexdigest()}.webp"


DATE_SLACK = 120  # seconds Google's date may be off before we call it wrong


SOURCE_BATCH = 100


_EFFECTIVE = "COALESCE(decision, source)"


SNAP_THUMB_WIDTH = 128
# Google thumbnails are fetched in paced batches: about 2 a second at most (more makes Google answer
# 429, too many requests, when other work runs too). After a 429 the batch halves and the next
# waits SNAP_BACKOFF, doubling each time up to SNAP_BACKOFF_MAX.
SNAP_PRINTS_PER_STEP = 80
SNAP_PRINTS_MIN = 20
SNAP_PRINT_GAP = 40  # seconds between batches
SNAP_BACKOFF = 600
SNAP_BACKOFF_MAX = 7200
SNAP_SLOW_SECONDS = 300  # time per step for downloads, deletes and uploads; new ones start until then
SNAP_LOCAL_BYTES_PER_STEP = 512 * 1024**2  # files here read per step to find copies of memories
SNAP_ACTIONS = ("album", "replace", "upload", "skip")
SNAP_DIR = DATA / "snapchat"
snapchat_state = collections.defaultdict(
    lambda: {"current": None, "working": {}, "error": "", "wanted": 0, "prints": 0, "next_batch": 0.0,
             "slow_until": 0.0, "backoff": 0, "batch": SNAP_PRINTS_PER_STEP}
)  # fmt: skip
_snap = {"paths": frozenset(), "skip": frozenset()}  # memory files, and files here they stand in for
_snap_tried = {}  # path -> when a replace last found Google still had the old copy
_snap_dirty = set()  # accounts whose matches must be worked out again


def _snap_album():
    return get_settings()["sources"]["snapchat"]["album_name"] or "Snapchat"


def snapchat_load(manifest):
    """Bring snap_items in line with one snapchat-memories.json (read again when it changes).
    Returns the paths of its memories."""
    manifest = str(manifest)
    known = {p for (p,) in q("SELECT path FROM snap_items WHERE manifest=?", (manifest,))}
    try:
        stamp = str(os.stat(manifest).st_mtime)
    except OSError:
        return known
    if meta_get(f"snap_manifest:{manifest}") == stamp:
        return known
    try:
        data = snapchat.read_manifest(manifest)
    except snapchat.BadManifest as e:
        log(str(e), "error")
        return known
    rows = []
    for it in data["items"]:
        try:
            fst = os.stat(it["file"])
        except OSError:
            continue  # listed but not here (yet)
        rows.append(
            (str(it["file"]), manifest, it["id"], it["kind"], it["taken"], it["lat"], it["lon"], it["sha1"],
             it["orig_sha1"], it["width"], it["height"], str(it["poster"]) if it["poster"] else None,
             fst.st_size, fst.st_mtime, time.time())
        )  # fmt: skip
    with db_lock:
        # A file that changed gets its fingerprint and match worked out again.
        CONN.executemany(
            """INSERT INTO snap_items (path, manifest, mid, kind, taken, lat, lon, sha1, orig_sha1, width,
                   height, poster, size, mtime, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET manifest=excluded.manifest, mid=excluded.mid, kind=excluded.kind,
               taken=excluded.taken, lat=excluded.lat, lon=excluded.lon, sha1=excluded.sha1,
               orig_sha1=excluded.orig_sha1, width=excluded.width, height=excluded.height, poster=excluded.poster,
               dhash=CASE WHEN snap_items.size=excluded.size AND snap_items.mtime=excluded.mtime
                     THEN snap_items.dhash END,
               match=CASE WHEN snap_items.size=excluded.size AND snap_items.mtime=excluded.mtime
                     THEN snap_items.match END,
               size=excluded.size, mtime=excluded.mtime, updated=excluded.updated""",
            rows,
        )
        CONN.commit()
    cache.bump()
    meta_set(f"snap_manifest:{manifest}", stamp)
    meta_set(f"snap_export:{manifest}", json.dumps(data["export"]))
    log(f"Snapchat memories: {len(rows)} in {rel(Path(manifest).parent)}", "info")
    _snap_dirty.add("*")
    reclaim_wake.set()
    return known | {r[0] for r in rows}


def snapchat_forget(manifests):
    """After a scan: rows of memory files gone from this server go (unless Google has them from
    GP Sync), and the lists the scan uses are made again."""
    gone = [p for p, state_ in q("SELECT path, state FROM snap_items") if state_ != "done" and not os.path.exists(p)]
    for i in range(0, len(gone), 500):
        part = gone[i : i + 500]
        q(f"DELETE FROM snap_items WHERE path IN ({','.join('?' * len(part))})", part)
    if gone:
        _snap_dirty.add("*")
    _snap_sets()


def _snap_sets():
    paths = frozenset(p for (p,) in q("SELECT path FROM snap_items"))
    # Files here that a memory stands in for: a copy not in Google (the memory is uploaded instead),
    # and the files of Google's copies (kept, or deleted as duplicates): never uploaded themselves.
    skip = {p for (p,) in q("SELECT local FROM snap_items WHERE local IS NOT NULL AND action='upload'")}
    skip |= {
        p
        for (p,) in q(
            """SELECT c.local FROM snap_copies c JOIN snap_items i ON i.path = c.path
               WHERE c.local IS NOT NULL AND i.action IN ('album','replace')"""
        )
    }
    _snap.update(paths=paths, skip=frozenset(skip))


def _snap_links():
    """Every link from a file here to the Snapchat memory it is a copy of, with the memory's moment
    (the earliest, if several): by path, by the file's SHA-1 (hex) and by Google's checksum (dedup).
    - the memory's own file, or the very same bytes (Snapchat's file, or the one in its zip);
    - a copy the Snapchat page matched in Google: the same file, taken at the same moment, or
      looking the same (pictures this close are the same snap; looser look-alikes aren't used),
      whatever the page does with it (keep, replace or delete as a duplicate)."""
    by_path, by_sha, by_dedup = {}, {}, {}

    def keep(d, k, t):
        if k and t:
            d[k] = min(float(t), d.get(k, float(t)))

    for local, sha1, orig, taken in q("SELECT local, sha1, orig_sha1, taken FROM snap_items"):
        keep(by_path, local, taken)
        keep(by_sha, sha1, taken)
        keep(by_sha, orig, taken)
    for local, dedup, taken in q(
        """SELECT c.local, c.dedup, i.taken FROM snap_copies c JOIN snap_items i ON i.path = c.path
           WHERE i.action = 'replace' OR c.how != 'looks_same' OR COALESCE(c.distance, 999) <= ?""",
        (snapchat.DUPLICATE_SAME,),
    ):
        keep(by_path, local, taken)
        keep(by_dedup, dedup, taken)
    return {"path": by_path, "sha": by_sha, "dedup": by_dedup}


_lookalikes_cache = [None, {}]  # (what it was worked out from, path -> moment)


def _snap_lookalikes():
    """Files here with no date inside that look the same as one memory (a picture fingerprint this
    close, the same kind) but weren't linked to it: path -> the memory's moment. Skipped when two
    memories taken at different moments look that close. Worked out again when the prints change."""
    stamp = (
        q("SELECT COUNT(*), MAX(updated) FROM snap_items")[0],
        q("SELECT COUNT(*), SUM(mtime) FROM snap_local")[0],
        sq("SELECT COUNT(*), SUM(mtime) FROM media_dates WHERE inside=0")[0],
    )
    if _lookalikes_cache[0] == stamp:
        return _lookalikes_cache[1]
    undated = {p for (p,) in sq("SELECT path FROM media_dates WHERE inside=0")}
    memories = {"photo": [], "video": []}
    for dhash, kind, taken in q("SELECT dhash, kind, taken FROM snap_items WHERE COALESCE(dhash, '') != ''"):
        with contextlib.suppress(ValueError):
            memories["video" if kind == "video" else "photo"].append((int(dhash, 16), float(taken)))
    found = {}
    for path, dhash in q("SELECT path, dhash FROM snap_local WHERE COALESCE(dhash, '') != ''"):
        if path not in undated:
            continue
        try:
            mine = int(dhash, 16)
        except ValueError:
            continue
        close = {t for fp, t in memories["video" if ext(path) in VIDEO_EXTS else "photo"]
                 if (mine ^ fp).bit_count() <= snapchat.DUPLICATE_SAME}  # fmt: skip
        if close and max(close) - min(close) <= snapchat.SAME_MOMENT:
            found[path] = min(close)
    _lookalikes_cache[:] = [stamp, found]
    return found


def snapchat_time(path, sha1hex=None, links=None):
    """The moment of the Snapchat memory this file is a copy of, or None. `links`: _snap_links()
    with "looks" (_snap_lookalikes()), read once for a whole list."""
    if links is None:
        links = {**_snap_links(), "looks": _snap_lookalikes()}
    dedup = _b64_hash(bytes.fromhex(sha1hex)) if sha1hex else ""
    for found in (
        links["path"].get(path),
        links["sha"].get(sha1hex) if sha1hex else None,
        links["dedup"].get(dedup) if dedup else None,
        links["looks"].get(path),
    ):
        if found:
            return found
    return None


def _snap_replaces(sha1hex):
    """Google's copy of this file belongs to a Snapchat memory (kept with the right date, replaced by
    the memory, or deleted as a duplicate): the Snapchat page takes care of it."""
    return bool(
        sha1hex
        and q(
            """SELECT 1 FROM snap_copies c JOIN snap_items i ON i.path = c.path
               WHERE c.dedup=? AND i.action IN ('album','replace') LIMIT 1""",
            (_b64_hash(bytes.fromhex(sha1hex)),),
        )
    )


def snapchat_account(st=None):
    """The account memories go to: the one picked on the Snapchat page, else the main account of
    the folder they are in."""
    accs = [a for a, _ in accounts()]
    picked = meta_get("snap_account") or ""
    if picked in accs:
        return picked
    row = q("SELECT path FROM snap_items LIMIT 1")
    if row:
        found = folder_map(st).get(top_folder(row[0][0]))
        if found in accs:
            return found
    return accs[0] if accs else ""


def snapchat_paused(account):
    return meta_get(f"snap_paused:{account}") == "1"


def _snap_local_step():
    """Fingerprint files here that may be copies of memories (labelled Snapchat or saved from an
    app): their SHA-1 finds Google's copy, and photos also get a picture fingerprint. Returns True
    if there is more to do."""
    cands = sq(f"SELECT path, size, mtime FROM provenance WHERE {_EFFECTIVE} IN ('snapchat','app_export')")
    known = {p: (s, m) for p, s, m in q("SELECT path, size, mtime FROM snap_local")}
    read = 0
    for path, size, mtime in cands:
        if known.get(path) == (size, mtime) or path in _snap["paths"]:
            continue
        if read >= SNAP_LOCAL_BYTES_PER_STEP:
            return True
        try:
            sha1 = media.sha1_file(path).hex()
        except OSError:
            sha1 = ""
        fp = ""
        if sha1 and ext(path) in THUMB_EXTS:
            with contextlib.suppress(Exception):
                fp = snapchat.dhash_file(path)
        q("INSERT OR REPLACE INTO snap_local VALUES (?,?,?,?,?)", (path, size, mtime, sha1, fp))
        _snap_dirty.add("*")  # a new copy here: match again
        read += size or 0
    return False


def _snap_memories():
    return [
        {
            "path": p,
            "kind": k,
            "taken": t,
            "dedups": [_b64_hash(bytes.fromhex(h)) for h in (s, o) if h and re.fullmatch(r"[0-9a-f]{40}", h)],
            "dhash": d or "",
            "width": w,
            "height": h_,
        }
        for p, k, t, s, o, d, w, h_ in q(
            "SELECT path, kind, taken, sha1, orig_sha1, dhash, width, height FROM snap_items ORDER BY taken"
        )
    ]


def snapchat_match_step(account, make_client=None):
    """Find each memory in the account's library, a little at a time. Returns True if it did work
    (it is called again soon) and False once everything is matched."""
    rows = q("SELECT path, kind, poster, dhash, match FROM snap_items")
    if not rows:
        return False
    track = snapchat_state[account]
    refreshed = float(meta_get(f"library_refreshed:{account}") or 0)
    if not refreshed:
        if account not in _refresh_requests:
            _refresh_requests.append(account)  # the library is read first
        return False
    # Fingerprints of the memories: the photo, or a video's first frame (saved by the script).
    done = 0
    for path, kind, poster, dh, _match in rows:
        if dh is not None:
            continue
        source = poster if kind == "video" else path
        fp = ""
        if source and os.path.isfile(source):
            with contextlib.suppress(Exception):
                fp = snapchat.dhash_file(source)
        q("UPDATE snap_items SET dhash=? WHERE path=?", (fp, path))
        done += 1
        if done >= 200:
            return True
    if _snap_local_step():
        return True
    matched = float(meta_get(f"snap_matched:{account}") or 0)
    if all(r[4] is not None for r in rows) and matched >= refreshed and not (_snap_dirty & {"*", account}):
        return False
    listed = (
        _library_rows(
            account,
            f"SELECT media_key, dedup_key, type, utc_timestamp, width, height, make FROM remote_media WHERE {_OWNED}",
        )
        or []
    )
    library = [(k, d, t, _seconds(ts), w, h) for k, d, t, ts, w, h, _make in listed]
    with_camera = [(k, d, t, _seconds(ts), w, h, mk) for k, d, t, ts, w, h, mk in listed]
    cameras = {r[0] for r in listed if r[6]}  # taken by a camera: an original, never replaced
    memories = _snap_memories()
    # Google's thumbnails of the items that could be copies, fingerprinted once and kept.
    first = snapchat.match(memories, library, {})
    wanted = snapchat.thumbs_wanted(memories, with_camera, first)
    prints = dict(q("SELECT media_key, dhash FROM snap_prints WHERE account=?", (account,)))
    missing = [k for k in wanted if k not in prints]
    track.update(wanted=len(wanted), prints=len(wanted) - len(missing))
    if missing:
        now = time.time()
        if now < max(track["next_batch"], track["slow_until"]):
            return False  # paced: the lane comes back within a minute
        client = (make_client or _reclaim_client)(account)
        got, slowed = [], None

        def one(key):
            try:
                data = client.api.get_thumbnail(key, width=SNAP_THUMB_WIDTH)
                with contextlib.suppress(Exception):  # kept: the Snapchat page shows it without asking Google
                    media.save_bytes(data, _small_thumb_path(account, key))
                return key, snapchat.dhash_bytes(data), None
            except Exception as e:
                if outage_kind(e):
                    return key, None, e
                return key, "", None  # not a picture Google can show: never a match

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(2) as pool:
            for key, fp, err in pool.map(one, missing[: track["batch"]]):
                if err is not None:
                    slowed = slowed or err
                elif fp is not None:
                    got.append((account, key, fp))
        with db_lock:
            CONN.executemany("INSERT OR REPLACE INTO snap_prints VALUES (?,?,?)", got)
            CONN.commit()
        track["prints"] += len(got)
        track["next_batch"] = time.time() + SNAP_PRINT_GAP
        if slowed is not None:
            # Google wants fewer requests: keep what came, wait longer, ask for less at a time.
            track["backoff"] = min(SNAP_BACKOFF_MAX, track["backoff"] * 2 or SNAP_BACKOFF)
            track["slow_until"] = time.time() + track["backoff"]
            track["batch"] = max(SNAP_PRINTS_MIN, track["batch"] // 2)
            print(f"Snapchat ({account}): Google asked to slow down ({outage_kind(slowed)}); "
                  f"next thumbnails in {track['backoff'] // 60} min", file=sys.stderr, flush=True)  # fmt: skip
        else:
            track["backoff"] = 0
            track["error"] = ""
        notify_change()
        return bool(got)
    owned = {r[0] for r in library}
    prints = {k: f for k, f in prints.items() if k in owned}
    local_rows = q("SELECT path, sha1, dhash FROM snap_local WHERE sha1 != ''")
    in_google = {r[1] for r in library}
    here = {_b64_hash(bytes.fromhex(h)): p for p, h, _f in local_rows}  # Google's copy -> the file here
    local = {p: f for p, h, f in local_rows if f and _b64_hash(bytes.fromhex(h)) not in in_google}
    found = snapchat.match(memories, library, prints, local)
    _snap_save(account, found, here, cameras)
    meta_set(f"snap_matched:{account}", str(time.time()))
    _snap_dirty.discard("*")
    _snap_dirty.discard(account)
    _snap_sets()
    counts = collections.Counter(f["match"] for f in found.values())
    log(
        f"Snapchat memories in {account}: {counts['same_file'] + counts['same_moment'] + counts['looks_same']} "
        f"already in Google Photos, {counts['local'] + counts['none']} not yet",
        "info",
    )
    return True


def _snap_save(account, found, here, cameras=frozenset()):
    rows = q("SELECT path, taken, decided, action FROM snap_items WHERE COALESCE(state,'') NOT IN ('done','queued')")
    updates, copy_rows, paths = [], [], []
    for path, taken, decided, action in rows:
        f = found.get(path)
        if not f:
            continue
        auto = snapchat.action_for(f, taken, DATE_SLACK, cameras)
        copies = f["copies"]
        if decided and (action in ("album", "replace")) != bool(copies):
            decided, action = 0, auto  # what the user chose no longer fits what Google has
        best = min(copies, key=lambda c: snapchat.HOW_ORDER.index(c["how"])) if copies else None
        updates.append(
            (account, f["match"], best["key"] if best else None, best["dedup"] if best else None,
             best["taken"] if best else None, best["distance"] if best else None, f["local"],
             action if decided else auto, decided, int(any(c["key"] in cameras for c in copies)), time.time(), path)
        )  # fmt: skip
        paths.append(path)
        copy_rows += [
            (path, c["key"], c["dedup"], c["taken"], c["how"], c["distance"], int(c["key"] in cameras),
             here.get(c["dedup"]))
            for c in copies
        ]  # fmt: skip
    with db_lock:
        CONN.executemany(
            """UPDATE snap_items SET account=?, match=?, google_key=?, google_dedup=?, google_taken=?, distance=?,
               local=?, action=?, decided=?, original=?, updated=? WHERE path=?""",
            updates,
        )
        CONN.executemany("DELETE FROM snap_copies WHERE path=?", [(p,) for p in paths])
        CONN.executemany(
            """INSERT OR REPLACE INTO snap_copies (path, media_key, dedup, taken, how, distance, original, local)
               VALUES (?,?,?,?,?,?,?,?)""",
            copy_rows,
        )
        CONN.commit()
    cache.bump()
    notify_change()


def _snap_copies(path):
    return [
        {"key": k, "dedup": d, "taken": t, "original": bool(o), "favorite": bool(f), "state": st or "", "how": h,
         "distance": dist}
        for k, d, t, o, f, st, h, dist in q(
            """SELECT media_key, dedup, taken, original, favorite, state, how, distance FROM snap_copies
               WHERE path=?""",
            (path,),
        )
    ]  # fmt: skip


def _snap_upload(client, account, path, taken, size, track):
    """Upload one memory with its own moment as the date. Returns (media key, SHA-1, status)."""
    from rich.progress import Progress

    name = rel(path)
    track["current"] = {"key": name, "step": "hashing", "done": 0, "total": size}
    digest = media.sha1_file(path)
    phases = []

    def progress(ev):
        phases.append(ev.get("phase"))
        if ev.get("phase") == "uploading":
            track["current"] = {"key": name, "step": "uploading", "done": ev.get("bytes_completed") or 0,
                                "total": size}  # fmt: skip

    with Progress(disable=True) as bar, google_library.upload_date(client, taken):
        result = client._upload_file(
            Path(path), digest, bar, force_upload=False, use_quota=False, saver=False, progress_callback=progress
        )
    key = next(iter(result.values()), "")
    if not key:
        raise RuntimeError("Google returned no media key")
    return key, digest, "exists" if "skipped" in phases else "uploaded"


def _snap_keep_google_copy(client, account, key, dedup, track):
    """Before Google's copy of a memory is deleted: keep it in Downloads, unless the same file is
    on this server already."""
    here = _is_hash(dedup) and q("SELECT 1 FROM snap_local WHERE sha1=?", (_digest(dedup).hex(),))
    if _local_copies(dedup) or here:
        return
    row = _library_rows(
        account, "SELECT file_name, size_bytes, utc_timestamp FROM remote_media WHERE media_key=?", (key,)
    )
    name, size, taken = (row or [("", 0, 0)])[0]
    taken = _seconds(taken)
    got, _ = _download(client, account, key, dedup, name or f"{key}.bin", size, taken, SNAP_DIR / account, track)
    _keep_download(account, got, key, size, taken)


def snapchat_step(account, make_client=None):
    """Do what the user started on the Snapchat page. Quick work first, so one slow download never
    holds the rest back: memories that only need the album are finished and added straight away
    (100 per album call, as many calls as needed). Then a few memories with slow work: duplicates in
    Google are kept on this server and deleted there, and memories are uploaded with their date
    (replace, upload). Returns True if anything was done."""
    if snapchat_paused(account):
        return False
    rows = q(
        """SELECT path, action, kind, taken, size, mtime, favorite, archived, caption, local
           FROM snap_items WHERE state='queued' AND account=? ORDER BY taken""",
        (account,),
    )
    later = q(
        "SELECT 1 FROM snap_items WHERE account=? AND state='done' AND in_album=0 AND new_key IS NOT NULL LIMIT 1",
        (account,),
    )
    if not rows and not later:
        return False
    track = snapchat_state[account]
    client = (make_client or _reclaim_client)(account)
    album = _snap_album()
    did, now = False, time.time()
    try:
        # 1. Quick: already in Google, nothing left to delete. Only the album.
        slow = []
        for row in rows:
            path, action, taken = row[0], row[1], row[3]
            copies = _snap_copies(path)
            keep, drop = snapchat.plan(action, copies, taken, DATE_SLACK)
            if action != "album" or any(c["state"] != "deleted" for c in drop):
                slow.append((row, keep, drop))
                continue
            if keep is None:
                q("UPDATE snap_items SET state='failed', error=? WHERE path=?",
                  ("Google's copy is gone: look for the memories again", path))  # fmt: skip
                continue
            if any(c["favorite"] for c in drop) and not keep["favorite"]:
                with contextlib.suppress(Exception):  # a deleted duplicate was a favourite: the copy kept is
                    client.api.set_favorite(keep["dedup"], True)
            _snap_finish(path, account, keep["key"], "exists", "")
            did = True
        if not _snap_album_pass(client, account, album, track):
            return did
        did = did or bool(rows and len(slow) < len(rows))
        # 2. Slow: downloads, deletes and uploads, several at once like a normal backup (Settings:
        # files at once), for a few minutes so the account's other Google work gets its turn.
        due = [x for x in slow if now - _snap_tried.get(x[0][0], 0) >= 100]
        did = _snap_slow_pass(client, account, due, track) or did
        if not _snap_album_pass(client, account, album, track):
            return did
        track["error"] = ""
    except Exception as e:
        track["error"] = outage_kind(e) or f"{type(e).__name__}: {e}"[:300]
        print(f"Snapchat ({account}): {track['error']}", file=sys.stderr, flush=True)
    finally:
        if did:
            _snap_sets()
            notify_change()
    return did


def _snap_slow_one(client, account, row, keep, drop, track):
    """One memory's slow work: delete Google's extra copies (kept here first when unsure), then
    upload the memory with its date (replace, upload). True if it got done. Outages are raised."""
    path, action, kind, taken, size, mtime, fav, arch, cap, local = row
    name = rel(path)
    started = time.monotonic()
    try:
        for c in drop:
            if c["state"] == "deleted":
                continue
            if not _snap_drop_copy(client, account, path, c, track):
                _snap_tried[path] = time.time()
                q("UPDATE snap_items SET error=? WHERE path=?",
                  ("Google hasn't deleted a copy yet: trying again soon", path))  # fmt: skip
                return False
        if action == "album":
            if keep is None:
                raise RuntimeError("Google's copy is gone: look for the memories again")
            if any(c["favorite"] for c in drop) and not keep["favorite"]:
                with contextlib.suppress(Exception):
                    client.api.set_favorite(keep["dedup"], True)
            _snap_finish(path, account, keep["key"], "exists", "")
            return True
        key, digest, status = _snap_upload(client, account, path, taken, size, track)
        if action == "replace":
            _restore_details(client, _b64_hash(digest), fav, arch, cap)
        _snap_finish(path, account, key, status, digest.hex(), size, mtime, local)
        ms = int((time.monotonic() - started) * 1000)
        save_upload(name, kind, size, ms, status, account)
        if status == "uploaded":
            add_stats(**({"videos": 1, "video_bytes": size, "video_ms": ms} if kind == "video"
                         else {"photos": 1, "photo_bytes": size, "photo_ms": ms}))  # fmt: skip
        when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(taken))
        log(f"Snapchat memory {name}: uploaded dated {when} UTC ({account})", "uploaded", name)
        return True
    except Exception as e:
        if outage_kind(e):
            raise
        msg = f"{type(e).__name__}: {e}"[:300]
        print(f"Snapchat: {name}: {msg}", file=sys.stderr, flush=True)
        q("UPDATE snap_items SET state='failed', error=? WHERE path=?", (msg, path))
        return False


def _snap_slow_pass(client, account, due, track):
    """Work through memories with slow work, as many at once as a normal backup uploads (one login,
    shared). New ones start until SNAP_SLOW_SECONDS have passed, or on pause or an outage (which is
    raised once every worker has stopped). Returns True if any got done."""
    if not due:
        return False
    fixed = pace.clamp(get_settings().get("upload_workers"))
    gate = pace.get(account, "upload")
    workers = min(fixed or pace.MAX, len(due))  # threads; the pace decides how many run at a time
    items = iter(due)
    lock = threading.Lock()
    stop = threading.Event()
    deadline = time.monotonic() + SNAP_SLOW_SECONDS
    result = {"did": False, "outage": None}

    def run():
        while True:
            with lock:
                if stop.is_set() or time.monotonic() > deadline or snapchat_paused(account):
                    return
                item = next(items, None)
            if item is None:
                return
            row, keep, drop = item
            size = row[4] or 0
            if not gate.wait(size, fixed, lambda: stop.is_set() or time.monotonic() > deadline):
                return
            slot = {"current": None}  # this worker's progress, shown on the page
            with lock:
                track["working"][row[0]] = slot
            how = "ok"
            try:
                if _snap_slow_one(client, account, row, keep, drop, slot):
                    result["did"] = True
                    notify_change()
            except Exception as e:
                how = pace.outcome(e)
                # Dynamic, and Google only asked to slow down: fewer at once, the rest go on (this
                # one stays queued). Otherwise everything stops.
                if not (how == "slow" and not fixed and gate.limit > pace.MIN):
                    result["outage"] = result["outage"] or e
                    stop.set()
            finally:
                gate.finished(size, how, fixed)
                with lock:
                    track["working"].pop(row[0], None)

    threads = [threading.Thread(target=run, daemon=True, name=f"snapchat {n}") for n in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if result["outage"]:
        raise result["outage"]
    return result["did"]


SNAP_ALBUM_CALLS = 60  # album calls per step at most (100 items each)


def _snap_album_pass(client, account, album, track):
    """Add finished memories to the album, 100 per call, until all are in (or Google refuses).
    Returns False when the album couldn't be added to."""
    for _ in range(SNAP_ALBUM_CALLS):
        later = q(
            """SELECT path, new_key FROM snap_items WHERE account=? AND state='done' AND in_album=0
               AND new_key IS NOT NULL LIMIT ?""",
            (account, SOURCE_BATCH),
        )
        if not later:
            return True
        added, left_out, ok = album_add(client, account, album, later)
        _snap_in_album(added)
        for path in left_out:  # Google can't find it now: leave it out instead of trying forever
            q("UPDATE snap_items SET in_album=-1 WHERE path=?", (path,))
        if not ok:
            track["error"] = f"Could not add to the album {album}"
            return False
        notify_change()
    return True


SNAP_SURE = 10  # a copy that looks this close to its memory is the same picture (real copies: 1-16)


def _snap_same_picture(c):
    """The memory on this server is certainly this copy's picture: the same file, taken in the same
    second, or looking all but identical. Then Google's copy isn't downloaded before it is deleted."""
    return c["how"] in ("same_file", "same_moment") or (
        c["how"] == "looks_same" and c.get("distance") is not None and c["distance"] <= SNAP_SURE
    )


def _snap_drop_copy(client, account, path, c, track):
    """Delete one of a memory's copies from Google. It is kept on this server first, unless the memory
    here is certainly the same picture (or the same file is here). True once Google no longer has it."""
    name = rel(path)
    if not _is_hash(c["dedup"]):
        raise RuntimeError("Google gave no usable checksum for its copy: look for the memories again")
    if client.api.find_remote_media_by_hash(_digest(c["dedup"])):
        same = _snap_same_picture(c)
        if not same:
            track["current"] = {"key": name, "step": "keeping", "done": 0, "total": 0}
            _snap_keep_google_copy(client, account, c["key"], c["dedup"], track)
        track["current"] = {"key": name, "step": "deleting", "done": 0, "total": 0}
        if not _delete_in_google(client, c["dedup"]):
            return False
        kept = "the memory here is the same picture" if same else "kept on this server"
        log(f"Deleted a copy of the Snapchat memory {name} from Google Photos ({account}); {kept}", "deleted", name)
    q("UPDATE snap_copies SET state='deleted', error='' WHERE path=? AND media_key=?", (path, c["key"]))
    return True


def _snap_in_album(paths):
    for i in range(0, len(paths), 500):
        part = paths[i : i + 500]
        q(f"UPDATE snap_items SET in_album=1 WHERE path IN ({','.join('?' * len(part))})", part)


def _snap_finish(path, account, key, status, sha1hex, size=None, mtime=None, local=None):
    """Google has the memory now: remember it, and count the file (and the copies here it stands in
    for) as backed up."""
    if size is None:
        size, mtime = q("SELECT size, mtime FROM snap_items WHERE path=?", (path,))[0]
    now = time.time()
    q("UPDATE snap_items SET state='done', error='', new_key=?, updated=? WHERE path=?", (key, now, path))
    # sha1 "" when Google's item is a different file (a camera-roll copy): never fingerprinted later.
    q(
        """INSERT OR REPLACE INTO files (path, size, mtime, status, media_key, error, attempts, updated, account, sha1)
           VALUES (?,?,?,?,?,'',0,?,?,?)""",
        (path, size, mtime, status, key, now, account, sha1hex),
    )
    locals_ = {local} | {p for (p,) in q("SELECT local FROM snap_copies WHERE path=? AND local IS NOT NULL", (path,))}
    for lp in locals_:
        try:
            fst = os.stat(lp) if lp else None
        except OSError:
            continue
        if fst is None:
            continue
        q(
            """INSERT INTO files (path, size, mtime, status, media_key, error, attempts, updated, account, sha1)
               VALUES (?,?,?,'exists',?,'',0,?,?,NULL)
               ON CONFLICT(path) DO UPDATE SET media_key=excluded.media_key, status='exists',
               updated=excluded.updated""",
            (lp, fst.st_size, fst.st_mtime, key, now, account),
        )


def snapchat_work(account, make_client=None):
    """The Snapchat part of an account's Google work."""
    if not _snap["paths"] or account != snapchat_account():
        return False
    try:
        busy = snapchat_match_step(account, make_client)
    except Exception as e:
        snapchat_state[account]["error"] = outage_kind(e) or f"{type(e).__name__}: {e}"[:300]
        raise
    return snapchat_step(account, make_client) or busy


def snapchat_start(account, actions=None, names=None):
    """Start the work for memories: every one with these actions, or these files."""
    if account not in dict(accounts()):
        raise ValueError("unknown account")
    if not meta_get(f"snap_matched:{account}"):
        raise ValueError("Still looking for these memories in Google Photos")
    rows = q(
        """SELECT path, action FROM snap_items WHERE account=? AND match IS NOT NULL
           AND COALESCE(state,'') IN ('', 'failed') AND action != 'skip'""",
        (account,),
    )
    if actions is not None:
        rows = [r for r in rows if r[1] in actions]
    if names is not None:
        wanted = {str(MEDIA / n) for n in names if clean_folder(n)}
        rows = [r for r in rows if r[0] in wanted]
    # Favourite, archive and caption of Google's copies are read now: they are gone once deleted.
    keys = [k for (k,) in q("SELECT media_key FROM snap_copies WHERE path IN (SELECT value FROM json_each(?))",
                            (json.dumps([r[0] for r in rows]),))]  # fmt: skip
    details = _library_rows(
        account,
        "SELECT media_key, is_favorite, is_archived, caption FROM remote_media WHERE media_key IN "
        "(SELECT value FROM json_each(?))",
        (json.dumps(keys),),
    )
    info = {k: (f, a, c) for k, f, a, c in details or []}
    for path, _action in rows:
        got = [info[k] for (k,) in q("SELECT media_key FROM snap_copies WHERE path=?", (path,)) if k in info]
        for (k,) in q("SELECT media_key FROM snap_copies WHERE path=?", (path,)):
            if k in info:
                q("UPDATE snap_copies SET favorite=? WHERE path=? AND media_key=?", (int(bool(info[k][0])), path, k))
        fav = any(f for f, _a, _c in got)
        arch = bool(got) and all(a for _f, a, _c in got)
        cap = next((c for _f, _a, c in got if c and not _junk_caption(c)), "")
        q(
            """UPDATE snap_items SET state='queued', error='', favorite=?, archived=?, caption=?, updated=?
               WHERE path=?""",
            (int(fav), int(arch), cap, time.time(), path),
        )
    reclaim_wake.set()
    notify_change()
    return {"queued": len(rows)}


def snapchat_set_action(names, action):
    """Choose what happens to these memories: album or replace (Google has copies), upload (it has
    none), skip, or auto (the automatic choice)."""
    if action not in (*SNAP_ACTIONS, "auto"):
        raise ValueError("unknown action")
    n = 0
    for path in [str(MEDIA / x) for x in names if clean_folder(x)]:
        row = q("SELECT taken FROM snap_items WHERE path=? AND COALESCE(state,'') NOT IN ('done','queued')", (path,))
        if not row:
            continue
        (taken,) = row[0]
        copies = _snap_copies(path)
        if action in ("album", "replace") and not copies:
            continue  # Google has no copy of it
        if action == "upload" and copies:
            continue  # it would be a duplicate: replace takes Google's copies' place
        if action == "auto":
            cams = {c["key"] for c in copies if c["original"]}
            auto = snapchat.action_for({"copies": copies}, taken, DATE_SLACK, cams)
            q("UPDATE snap_items SET action=?, decided=0, state=NULL WHERE path=?", (auto, path))
        else:
            q("UPDATE snap_items SET action=?, decided=1, state=NULL WHERE path=?", (action, path))
        n += 1
    _snap_sets()
    return {"updated": n}


def snapchat_report(account="", action="", limit=120, offset=0):
    """What the Snapchat page shows: the export, how far the search in Google is, what will happen
    to each memory and how it's going."""
    account = account or snapchat_account()
    manifests = []
    for (manifest,) in q("SELECT DISTINCT manifest FROM snap_items"):
        try:
            export = json.loads(meta_get(f"snap_export:{manifest}") or "{}")
        except ValueError:
            export = {}
        manifests.append({"folder": rel(Path(manifest).parent), "export": export})
    rows = q(
        """SELECT path, kind, taken, lat, lon, match, distance, google_key, google_taken, local, action, decided,
                  state, error, new_key, account, dhash FROM snap_items ORDER BY taken DESC"""
    )
    counts = collections.defaultdict(lambda: {"total": 0, "done": 0, "queued": 0, "failed": 0, "photos": 0})
    matches = collections.Counter()
    for r in rows:
        if r[5] is None:
            continue
        c = counts[r[10] or "upload"]
        c["total"] += 1
        c["photos"] += r[1] == "photo"
        if r[12] in ("done", "queued", "failed"):
            c[r[12]] += 1
        matches[r[5]] += 1
    picked = [r for r in rows if r[5] is not None and (not action or r[10] == action)]
    all_copies = collections.defaultdict(list)
    for path, key, dedup, taken, how, dist, orig, fav, st in q(
        "SELECT path, media_key, dedup, taken, how, distance, original, favorite, state FROM snap_copies"
    ):
        all_copies[path].append({"key": key, "dedup": dedup, "taken": taken, "how": how, "distance": dist,
                                 "original": bool(orig), "favorite": bool(fav), "state": st or ""})  # fmt: skip
    # Duplicates: copies in Google that go (kept on this server first), and how many are gone already.
    dupes = {"total": 0, "deleted": 0}
    roles = {}
    for r in rows:
        if r[5] is None:
            continue
        keep, drop = snapchat.plan(r[10], all_copies.get(r[0], []), r[2], DATE_SLACK)
        roles[r[0]] = (keep, drop)
        dupes["total"] += len(drop)
        dupes["deleted"] += sum(c["state"] == "deleted" for c in drop)

    def url(key):
        return f"https://photos.google.com/photo/{urllib.parse.quote(key, safe='')}" if key else ""

    def copies_of(path):
        keep, drop = roles.get(path, (None, []))
        gone = {c["key"] for c in drop}
        return [
            {
                "key": c["key"],
                "taken": c["taken"],
                "how": c["how"],
                "distance": c["distance"],
                "camera": c["original"],
                "role": "keep" if keep is c else "delete" if c["key"] in gone else "leave",
                "state": c["state"],
                "url": url(c["key"]) if c["state"] != "deleted" else "",
            }
            for c in all_copies.get(path, [])
        ]

    items = [
        {
            "name": rel(r[0]),
            "kind": r[1],
            "taken": r[2],
            "place": [r[3], r[4]] if r[3] is not None else None,
            "match": r[5],
            "distance": r[6],
            "google": {"key": r[7], "taken": r[8], "url": url(r[7])} if r[7] else None,
            "copies": copies_of(r[0]),
            "local": rel(r[9]) if r[9] else "",
            "action": r[10],
            "decided": bool(r[11]),
            "state": r[12] or "",
            "error": r[13] or "",
            "url": url(r[14]),
        }
        for r in picked[offset : offset + limit]
    ]
    track = snapchat_state[account]
    working = [w["current"] for w in list(track["working"].values()) if w["current"]]
    refreshed = meta_get(f"library_refreshed:{account}")
    matched = meta_get(f"snap_matched:{account}")
    return {
        "account": account,
        "picked": meta_get("snap_account") or "",
        "album": _snap_album(),
        "manifests": manifests,
        "memories": len(rows),
        "fingerprinted": sum(1 for r in rows if r[16] is not None),
        "checked": sum(1 for r in rows if r[5] is not None),
        "thumbs": {"done": track["prints"], "total": track["wanted"]},
        "slow_until": track["slow_until"] if track["slow_until"] > time.time() else None,
        "refreshed": float(refreshed) if refreshed else None,
        "matched": float(matched) if matched else None,
        "searching": bool(rows) and (not matched or any(r[5] is None for r in rows) or bool(_snap_dirty)),
        "counts": {a: counts[a] for a in SNAP_ACTIONS},
        "duplicates": dupes,
        "matches": dict(matches),
        "action": action,
        "items": items,
        "more": max(0, len(picked) - offset - limit),
        "paused": snapchat_paused(account),
        "held": state.get("snap_held", 0),
        "exporting": state.get("snap_exporting", []),
        "current": working[0] if working else None,  # the first, for older pages
        "working": working,
        "error": track["error"],
    }


def snapchat_summary():
    """Snapchat memories per account, for the status: how many are queued, done and paused."""
    out = {}
    for acc, st_, n in q(
        """SELECT account, COALESCE(state, ''), COUNT(*) FROM snap_items
           WHERE account IS NOT NULL AND COALESCE(action, '') != 'skip' GROUP BY account, state"""
    ):
        a = out.setdefault(acc, {"queued": 0, "done": 0, "failed": 0, "total": 0, "paused": False})
        a["total"] += n
        if st_ in ("queued", "done", "failed"):
            a[st_] += n
    for acc, a in out.items():
        a["paused"] = snapchat_paused(acc)
    return out


def snapchat_pick_account(account):
    if account and account not in dict(accounts()):
        raise ValueError("unknown account")
    meta_set("snap_account", account)
    # Memories not done yet are looked for again in the account now picked.
    q("UPDATE snap_items SET match=NULL, action=NULL, decided=0, state=NULL, error='' "
      "WHERE COALESCE(state,'') != 'done'")  # fmt: skip
    _snap_dirty.add("*")
    _snap_sets()
    reclaim_wake.set()
    return {"ok": True, "account": snapchat_account()}
