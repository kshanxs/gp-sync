"""iPhone Live Photos: join the photo and its video into one Google motion photo, and fix the ones sent apart."""

import collections
import contextlib
import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

import downloads
import google_library
import livephoto
import media
from albums import _b64_hash, _refresh_requests
from config import DATA, DONE, PAUSE_FILE, ext, rel
from google_accounts import folder_targets
from google_library import (
    _delete_in_google,
    _is_hash,
    _library_rows,
    _main_account,
    _reclaim_client,
    _refresh_lock,
    _reupload,
    outage_kind,
    reclaim_wake,
)
from reclaim import _junk_caption, _restore_details
from schedule import upload_allowed
from store import CONN, db_lock, log, meta_get, notify_change, q, qmany, sq


def uploads_paused(account=None):
    """Folder uploads are paused: for every account (Sync's Pause all, kept in PAUSE_FILE), or for
    this one (its own Pause on Sync)."""
    if PAUSE_FILE.exists():
        return True
    return account is not None and meta_get(f"uploads_paused:{account}") == "1"


# ---- iPhone Live Photos
# A Live Photo is a still (HEIC/JPEG) and a short MOV linked by a content identifier inside both.
# Google shows a motion photo only when it gets one file, so a pair in the same backed-up folder
# (anywhere below it: phone backup apps spread files over subfolders) goes up as one motion photo
# (livephoto.py), and its MOV is never sent alone. A still whose video hasn't arrived waits up to
# LIVE_WAIT. Pairs that went up as two items before (older versions, or the video came late) are
# fixed in Google: the motion photo is uploaded, and once Google's library shows it as a motion photo
# the old still and the separate video go to Google's Trash (restorable there for 60 days), with
# favourite, archive and caption carried over.
LIVE_DIR = DATA / "live"
LIVE_WAIT = 3600  # seconds a new still waits for its video
LIVE_CHECK_EVERY = 300  # seconds between library reads while motion photos wait for Google
LIVE_GIVE_UP = 6 * 3600  # Google never showed it as a motion photo: stop (nothing is deleted)
LIVE_BATCH = 4  # motion photos uploaded per step and account
_live_partner = {}  # still path -> MOV path, from the last scan
_live_broken = set()  # stills that couldn't be joined this run: their halves go up as two files
_live_refresh_at = {}  # account -> when a library read was last asked for
live_state = collections.defaultdict(lambda: {"current": None, "error": ""})


def live_ids(files):
    """Content identifiers of stills and MOVs ({path: cid or ""}), read once per file version.
    Only folders with a MOV in them are looked at: without one there is no pair."""
    with_mov = {top for top, p, _s, _m in files if ext(p) in livephoto.VIDEO_EXTS}
    now = time.time()
    # New stills are read anywhere: one may be waiting for its video.
    files = [f for f in files if f[0] in with_mov or now - f[3] < LIVE_WAIT]
    if not files:
        return {}
    known = {p: (s, m, c) for p, s, m, c in q("SELECT path, size, mtime, cid FROM live_ids")}
    out, new = {}, []
    for _top, path, size, mtime in files:
        k = known.get(path)
        if k and k[0] == size and k[1] == mtime:
            out[path] = k[2] or ""
            continue
        cid = livephoto.content_id(path) or ""
        out[path] = cid
        new.append((path, size, mtime, cid))
        if len(new) >= 200:
            with db_lock:
                CONN.executemany("INSERT OR REPLACE INTO live_ids VALUES (?,?,?,?)", new)
                CONN.commit()
            new = []
    if new:
        with db_lock:
            CONN.executemany("INSERT OR REPLACE INTO live_ids VALUES (?,?,?,?)", new)
            CONN.commit()
    return out


def live_pairs(files):
    """{still: mov} for the Live Photos in the backed-up folders: one still per video (the first by
    path when the folder has the same photo twice), matched within the same top folder."""
    ids = live_ids(files)
    stills, movs = {}, {}
    for top, path, _s, _m in sorted(files, key=lambda f: f[1]):
        cid = ids.get(path)
        if not cid:
            continue
        side = movs if ext(path) in livephoto.VIDEO_EXTS else stills
        side.setdefault((top, cid), path)
    return {s: movs[k] for k, s in stills.items() if k in movs}


def live_plan(files, todo, copies_todo, now=None):
    """Hold back what belongs to a Live Photo: its MOV (sent inside the still) and a new still whose
    video hasn't arrived yet. Pairs already sent as two items are queued to be fixed."""
    now = now or time.time()
    pairs = live_pairs(files)
    failed = {s for (s,) in q("SELECT DISTINCT still FROM live_fix WHERE state='failed'")}
    pairs = {s: m for s, m in pairs.items() if s not in failed and s not in _live_broken}
    _live_partner.clear()
    _live_partner.update(pairs)
    movs = set(pairs.values())
    ids = {p: c for p, _s, _m, c in q("SELECT path, size, mtime, cid FROM live_ids WHERE cid != ''")}
    waiting = {
        path
        for _top, path, _s, mtime in files
        if ext(path) in livephoto.STILL_EXTS and ids.get(path) and path not in pairs and now - mtime < LIVE_WAIT
    }

    def keep(item):
        return item[0] not in movs and item[0] not in waiting

    live_queue_fixes(pairs)
    return [i for i in todo if keep(i)], [i for i in copies_todo if keep(i)]


def _live_rows(path, account):
    """(status, media_key) of a file in an account: its main backup row or its copy row."""
    r = q("SELECT status, media_key FROM files WHERE path=? AND COALESCE(account, '')=?", (path, account))
    if not r and account == _main_account(""):
        r = q("SELECT status, media_key FROM files WHERE path=? AND account IS NULL", (path,))
    return r[0] if r else (q("SELECT status, media_key FROM copies WHERE path=? AND account=?", (path, account))
                           or [(None, None)])[0]  # fmt: skip


def live_queue_fixes(pairs):
    """Queue pairs whose still is in an account as its own item (the video separate, or not there)."""
    if not pairs:
        return 0
    done = {(s, a) for s, a in q("SELECT still, account FROM live_fix")}
    rows = q(
        """SELECT path, COALESCE(account, ''), status, media_key FROM files
           WHERE path IN (SELECT value FROM json_each(?))
           UNION ALL SELECT path, account, status, media_key FROM copies
           WHERE path IN (SELECT value FROM json_each(?))""",
        (json.dumps(list(pairs)), json.dumps(list(pairs))),
    )
    n = 0
    for still, account, status_, key in rows:
        account = account or _main_account("")
        if status_ not in DONE or not key or (still, account) in done:
            continue
        mov = pairs[still]
        mstatus, mkey = _live_rows(mov, account)
        if mstatus in DONE and mkey == key:
            continue  # already one motion photo
        q(
            """INSERT OR IGNORE INTO live_fix (still, account, mov, state, error, updated)
               VALUES (?,?,?,'queued','',?)""",
            (still, account, mov, time.time()),
        )
        done.add((still, account))
        n += 1
    if n:
        log(f"Live Photos: {n} sent before as a photo and a separate video will become motion photos", "info")
        reclaim_wake.set()
    return n


def _live_set_row(path, account, size, mtime, status, key):
    """Point a file's row in this account at the motion photo (its main backup row or its copy row)."""
    in_files = q("SELECT 1 FROM files WHERE path=? AND COALESCE(account, ?)=?", (path, account, account))
    in_copies = q("SELECT 1 FROM copies WHERE path=? AND account=?", (path, account))
    if in_copies or not (in_files or _folder_main(path) in (account, None)):
        q(
            """INSERT INTO copies (path, account, size, mtime, status, media_key, error, attempts, updated)
               VALUES (?,?,?,?,?,?,'',0,?)
               ON CONFLICT(path, account) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
               status=excluded.status, media_key=excluded.media_key, error='', attempts=0,
               updated=excluded.updated""",
            (path, account, size, mtime, status, key, time.time()),
        )
        return
    q(
        """INSERT INTO files (path, size, mtime, status, media_key, error, attempts, updated, account)
           VALUES (?,?,?,?,?,'',0,?,?)
           ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, status=excluded.status,
           media_key=excluded.media_key, error='', attempts=0, updated=excluded.updated,
           account=excluded.account""",
        (path, size, mtime, status, key, time.time(), account),
    )


def _folder_main(path):
    """The first account of the folder a file is in, or None."""
    accs = folder_targets().get(rel(path).split("/", 1)[0])
    return accs[0] if accs else None


def _live_uploaded(still, mov, account, copy, key, status, dedup):
    """A still went up joined with its video: the video's row points at the same item."""
    try:
        st_ = os.stat(mov)
    except OSError:
        return
    if copy:
        q(
            """INSERT INTO copies (path, account, size, mtime, status, media_key, error, attempts, updated)
               VALUES (?,?,?,?,?,?,'',0,?)
               ON CONFLICT(path, account) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
               status=excluded.status, media_key=excluded.media_key, error='', attempts=0,
               updated=excluded.updated""",
            (mov, account, st_.st_size, st_.st_mtime, status, key, time.time()),
        )
    else:
        q(
            """INSERT INTO files (path, size, mtime, status, media_key, error, attempts, updated, account)
               VALUES (?,?,?,?,?,'',0,?,?)
               ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, status=excluded.status,
               media_key=excluded.media_key, error='', attempts=0, updated=excluded.updated,
               account=excluded.account""",
            (mov, st_.st_size, st_.st_mtime, status, key, time.time(), account),
        )
    q(
        """INSERT OR REPLACE INTO live_fix (still, account, mov, state, new_key, new_dedup, error, uploaded, updated,
                                            fmt)
           VALUES (?,?,?,'uploaded',?,?,'',?,?,2)""",
        (still, account, mov, key, dedup, time.time(), time.time()),
    )


def _live_item(account, key):
    """(dedup key, motion?, favourite, archived, caption, in the Trash?) of a media key, or None."""
    rows = _library_rows(
        account,
        """SELECT dedup_key, COALESCE(is_micro_video, 0), COALESCE(is_favorite, 0), COALESCE(is_archived, 0),
                  caption, COALESCE(trash_timestamp, 0) != 0 FROM remote_media WHERE media_key=? OR dedup_key=?
           ORDER BY is_canonical DESC LIMIT 1""",
        (key, key),
    )
    return rows[0] if rows else None


def _live_video_of(still):
    """The video of a Live Photo still, or None."""
    still = str(still)
    if still in _live_partner:
        return _live_partner[still]
    rows = q("SELECT mov FROM live_fix WHERE still=? AND state NOT IN ('skipped', 'failed') LIMIT 1", (still,))
    return rows[0][0] if rows else None


def _live_part(path):
    """True for the still or the video of a Live Photo that GP Sync sends, or sent, as one motion photo."""
    path = str(path)
    rows = {st_ for (st_,) in q("SELECT state FROM live_fix WHERE still=? OR mov=?", (path, path))}
    if rows & {"done", "uploaded", "redate"}:
        return True
    if rows & {"skipped", "failed"}:
        return False  # left as a photo and a video
    return path in _live_partner or path in _live_partner.values()


def _live_name(account, dedup):
    """Google's file name for an item, or ""."""
    rows = _library_rows(account, "SELECT file_name FROM remote_media WHERE dedup_key=? LIMIT 1", (dedup,))
    return (rows[0][0] or "") if rows else ""


def _live_ours(account, dedup):
    """True for a motion photo GP Sync 1.9.0-1.9.2 made (a JPEG copy named <name>.MP.jpg)."""
    return bool(dedup) and _live_name(account, dedup).endswith(".MP.jpg")


LIVE_PEEK = 512 * 1024  # bytes of a photo read to find its content identifier


def _live_peek_id(client, key, kind):
    """The Live Photo content identifier inside a Google item (read-only download): from the start
    of a photo, or from a whole short video. None if there is none."""
    import requests

    r = client.api.get_download_urls(key)
    five = (r.get("1") or {}).get("5") or {}
    url = (five.get("2") or {}).get("6") if kind == 1 else ((five.get("5") or {}).get("2") or {}).get("5")
    if not url:
        return None
    headers = {"Authorization": f"Bearer {client.api.bearer_token}", "User-Agent": client.api.user_agent}
    with requests.get(url, headers=headers, stream=True, timeout=60) as resp:
        resp.raise_for_status()
        if kind == 1:
            got = b""
            for block in resp.iter_content(64 * 1024):
                got += block
                if len(got) >= LIVE_PEEK:
                    break
            return livephoto._apple_makernote_id(got)
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".mov", dir=LIVE_DIR)
        try:
            with os.fdopen(fd, "wb") as f:
                for n, block in enumerate(resp.iter_content(1024 * 1024)):
                    if n * 1024 * 1024 > livephoto.MAX_VIDEO_BYTES:
                        return None
                    f.write(block)
            return livephoto.video_info(tmp)[0]
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _live_same_shot(client, account, cid, taken, keep_pixels, skip):
    """Other copies of this Live Photo in Google: items taken at the same moment (to the millisecond)
    whose content identifier, read from the item itself, is this Live Photo's. A name or a time alone
    is never enough: iPhones reuse names, and different photos can share a time. Returns (to trash:
    [(dedup, favourite)], kept: [file names of copies with more pixels, left alone])."""
    if not cid or not taken:
        return [], []
    marks = ",".join("?" * len(taken))
    rows = _library_rows(
        account,
        f"""SELECT media_key, dedup_key, type, COALESCE(width, 0) * COALESCE(height, 0), COALESCE(is_favorite, 0),
                   file_name, COALESCE(is_micro_video, 0) FROM remote_media
               WHERE utc_timestamp IN ({marks}) AND origin='self' AND is_canonical
               AND COALESCE(trash_timestamp, 0)=0 AND COALESCE(is_locked, 0)=0""",
        tuple(taken),
    )
    gone, kept = [], []
    for key, dedup, kind, pixels, fav, name, motion in rows or []:
        if dedup in skip or key in skip or not _is_hash(dedup) or kind not in (1, 2):
            continue
        if motion and not _live_ours(account, dedup):
            continue  # a motion photo the phone made is never removed
        try:
            if _live_peek_id(client, key, kind) != cid:
                continue
        except Exception as e:
            if outage_kind(e):
                raise
            continue
        if kind == 1 and keep_pixels and pixels > keep_pixels:
            kept.append(name or key)
            continue
        gone.append((dedup, fav))
    return gone, kept


def _live_taken(account, *dedups):
    """Google's capture times (ms) of these items."""
    out = set()
    for d in dedups:
        if d:
            rows = _library_rows(account, "SELECT utc_timestamp FROM remote_media WHERE dedup_key=?", (d,))
            out |= {t for (t,) in rows or [] if t}
    return out


def _live_ask_refresh(account):
    if time.time() - _live_refresh_at.get(account, 0) >= LIVE_CHECK_EVERY:
        _live_refresh_at[account] = time.time()
        with _refresh_lock:
            if account not in _refresh_requests:
                _refresh_requests.append(account)


def _live_fail(still, account, error):
    q("UPDATE live_fix SET state='failed', error=?, updated=? WHERE still=? AND account=?",
      (error[:500], time.time(), still, account))  # fmt: skip
    log(f"Live Photo {rel(still)} ({account}): {error}", "failed", rel(still))


def _live_skip(still, account, why):
    q("UPDATE live_fix SET state='skipped', error=?, updated=? WHERE still=? AND account=?",
      (why, time.time(), still, account))  # fmt: skip


def _live_leftovers(account, still, mov, new_key, new_dedup, *known):
    """Dedup keys of the old items still visible in Google (not in its Trash): the ones noted when
    the pair was queued, the items the two files' rows point at now (read again after a fresh library
    read: a key noted earlier can be empty), and a video Google has under the MOV's own file name and
    exact size (GP Sync sent the halves under their file names)."""
    found = list(known)
    for path in (still, mov):
        key = _live_rows(path, account)[1]
        if key and key != new_key and (it := _live_item(account, key)):
            found.append(it[0])
    with contextlib.suppress(OSError):
        rows = _library_rows(
            account,
            """SELECT dedup_key FROM remote_media WHERE file_name=? AND type=2 AND size_bytes=? AND media_key!=?
               AND COALESCE(trash_timestamp, 0)=0""",
            (os.path.basename(mov), os.path.getsize(mov), new_key),
        )
        found += [d for (d,) in rows or []]
    out = []
    for d in dict.fromkeys(found):
        if not d or not _is_hash(d) or d == new_dedup:
            continue
        it = _live_item(account, d)
        if it and not it[5]:  # still there and not in the Trash already
            out.append(d)
    return out


def _live_send(client, account, still, mov, track, when=None):
    """Upload the joined motion photo, dated `when` (None: Google reads the photo's own date).
    Returns (media key, dedup key)."""
    from rich.progress import Progress

    work = LIVE_DIR / "work" / f"fix-{account}-{hashlib.sha1(still.encode()).hexdigest()[:16]}"
    try:
        motion = livephoto.build(still, mov, work)
        digest = media.sha1_file(motion)
        size = motion.stat().st_size

        def progress(ev):
            if ev.get("phase") == "uploading":
                track["current"] = {"key": rel(still), "step": "uploading", "done": ev.get("bytes_completed") or 0,
                                    "total": size}  # fmt: skip

        with Progress(disable=True) as bar, google_library.upload_date(client, when):
            result = client._upload_file(
                motion, digest, bar, force_upload=False, use_quota=False, saver=False, progress_callback=progress
            )
        key = next(iter(result.values()), "")
        if not key:
            raise RuntimeError("Google returned no media key")
        return key, _b64_hash(digest)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _live_pixels(still):
    """Pixels in the local photo (what the motion photo keeps), or 0."""
    try:
        from PIL import Image

        media._enable_heif()
        with Image.open(still) as im:
            return im.size[0] * im.size[1]
    except Exception:
        return 0


def _live_native(client, account, still, old_still, prev_motion):
    """A Live Photo Google already has as a motion photo (the iPhone app uploaded it, not GP Sync),
    taken at the same moment and with this Live Photo's content identifier: (media key, dedup key)."""
    taken = _live_taken(account, old_still, prev_motion)
    if not taken:
        return None
    marks = ",".join("?" * len(taken))
    rows = _library_rows(
        account,
        f"""SELECT media_key, dedup_key, file_name FROM remote_media WHERE utc_timestamp IN ({marks})
            AND COALESCE(is_micro_video, 0)=1 AND origin='self' AND is_canonical AND COALESCE(trash_timestamp, 0)=0""",
        tuple(taken),
    )
    cid = livephoto.still_id(still)
    for key, dedup, name in rows or []:
        if (name or "").endswith((".MP.jpg", ".MP.HEIC", ".MP.JPG")) or dedup == prev_motion:
            continue  # made by GP Sync, not the phone
        with contextlib.suppress(Exception):
            if cid and _live_peek_id(client, key, 1) == cid:
                return key, dedup
    return None


def _live_google_date(account, dedup):
    """The date Google shows for an item (unix seconds), or None."""
    rows = _library_rows(account, "SELECT utc_timestamp FROM remote_media WHERE dedup_key=? LIMIT 1", (dedup,))
    return rows[0][0] / 1000 if rows and rows[0][0] else None


def _live_date(still, mov, fallback=None):
    """The date to send with a Live Photo: None when the photo keeps its own date (Google reads it),
    else when the video was taken (Apple writes it in the MOV), else `fallback`. Without a date sent,
    Google would show the day the file was saved on this server."""
    try:
        fst = os.stat(still)
    except OSError:
        return fallback
    if date_facts(still, fst.st_size, fst.st_mtime) != 0:
        return None
    return livephoto.video_date(mov) or fallback


LIVE_DATE_SLACK = 120  # seconds Google's date may differ from the video's before it is corrected


def live_check_dates(account):
    """Motion photos whose photo has no date inside and that Google shows on another day than the
    video was taken (sent before the date was given): queue them to go up again with that date. Only
    GP Sync's own uploads, and only one Google still has byte for byte as rebuilt here (checked
    when it is replaced). Returns how many were queued."""
    rows = q(
        """SELECT still, mov, new_dedup, COALESCE(uploaded, 0) FROM live_fix
           WHERE account=? AND state='done' AND fmt=2 AND dated IS NULL""",
        (account,),
    )
    n = 0
    for still, mov, dedup, uploaded in rows:
        want = _live_date(still, mov) if uploaded else None  # uploaded=0: the phone's own upload
        if want is not None:
            shown = _live_google_date(account, dedup)
            if shown is None:
                continue  # not in this server's copy of the library yet: checked again later
            if abs(shown - want) > LIVE_DATE_SLACK:
                q("UPDATE live_fix SET state='redate', error='', updated=? WHERE still=? AND account=?",
                  (time.time(), still, account))  # fmt: skip
                n += 1
                continue
        q("UPDATE live_fix SET dated=1 WHERE still=? AND account=?", (still, account))
    if n:
        log(f"Live Photos: {n} motion photos show the wrong date in Google ({account}); they go up again "
            "dated when the video was taken", "info")  # fmt: skip
    return n


def _live_redate(client, account, still, mov, new_key, new_dedup, track):
    """Upload a motion photo again with the video's date: Google's copy is deleted only once the file
    rebuilt here is checked to be the same, byte for byte. Returns True when it was sent."""
    want = _live_date(still, mov)
    if want is None:
        q("UPDATE live_fix SET state='done', dated=1 WHERE still=? AND account=?", (still, account))
        return False
    work = LIVE_DIR / "work" / f"date-{account}-{hashlib.sha1(still.encode()).hexdigest()[:16]}"
    try:
        motion = livephoto.build(still, mov, work)
        digest = media.sha1_file(motion)
        if _b64_hash(digest) != new_dedup:  # not what Google has: never delete it
            q("UPDATE live_fix SET state='done', dated=1 WHERE still=? AND account=?", (still, account))
            log(f"Live Photo {rel(still)}: its date in Google wasn't changed, the file here differs from "
                f"Google's ({account})", "info", rel(still))  # fmt: skip
            return False
        it = _live_item(account, new_dedup)
        fav, arch, cap = (int(bool(it[2])), int(bool(it[3])), it[4] or "") if it else (0, 0, "")
        if client.api.find_remote_media_by_hash(digest):
            track["current"] = {"key": rel(still), "step": "deleting", "done": 0, "total": 0}
            if not _delete_in_google(client, new_dedup, media_key=new_key):
                return False  # tried again next step
        size = motion.stat().st_size
        key = _reupload(client, motion, new_dedup, size, rel(still), track, when=want)
        if key is None:
            return False  # Google hasn't let go of it yet
    finally:
        shutil.rmtree(work, ignore_errors=True)
    q("""UPDATE live_fix SET state='uploaded', new_key=?, uploaded=?, favorite=?, archived=?, caption=?,
         dated=1, error='', updated=? WHERE still=? AND account=?""",
      (key, time.time(), fav, arch, cap, time.time(), still, account))  # fmt: skip
    for path in (still, mov):
        with contextlib.suppress(OSError):
            fst = os.stat(path)
            status_ = _live_rows(path, account)[0]
            _live_set_row(path, account, fst.st_size, fst.st_mtime, status_ if status_ in DONE else "uploaded", key)
    log(f"Live Photo {rel(still)} went up again dated {time.strftime('%Y-%m-%d %H:%M', time.gmtime(want))} UTC, "
        f"when its video was taken ({account})", "fixed", rel(still))  # fmt: skip
    return True


def fix_dict_key_failures():
    """Files that went up but showed as failed because Google's key came back as a dict (see
    _fix_media_keys): marked as in Google with their key from the library list, or tried again."""
    bad = "%type 'dict' is not supported%"
    n = 0
    for table in ("files", "copies"):
        rows = q(f"SELECT path, account FROM {table} WHERE status='failed' AND error LIKE ?", (bad,))
        for path, account in rows:
            owner = account or _main_account("")
            try:
                dedup = _b64_hash(media.sha1_file(path))
            except OSError:
                continue
            found = _library_rows(owner, "SELECT media_key FROM remote_media WHERE dedup_key=? AND is_canonical "
                                         "AND COALESCE(trash_timestamp, 0)=0 LIMIT 1", (dedup,))  # fmt: skip
            if found and found[0][0]:
                q(
                    f"UPDATE {table} SET status='exists', media_key=?, error='', attempts=0, updated=? "
                    "WHERE path=? AND COALESCE(account, '')=?",
                    (found[0][0], time.time(), path, account or ""),
                )
            else:  # not in the library list yet: try again (Google's key now reads as text)
                q(f"UPDATE {table} SET attempts=0 WHERE path=? AND COALESCE(account, '')=?", (path, account or ""))
            n += 1
    if n:
        log(f"{n} files that went up but showed as failed (a key Google sent was misread) are fixed", "info")
    return n


def live_fix_step(account, make_client=None):
    """Replace Live Photos sent as two items with one motion photo each. Returns True if it did work."""
    rows = q(
        """SELECT still, mov, state, new_key, new_dedup, uploaded, favorite, archived, caption, old_still,
                  old_mov, updated, prev_motion FROM live_fix
           WHERE account=? AND state IN ('queued', 'uploaded', 'redate') ORDER BY state DESC, still""",
        (account,),
    )
    if uploads_paused(account) or not upload_allowed():
        return False
    if live_check_dates(account):
        return True
    if not rows:
        return False
    track = live_state[account]
    make_client = make_client or _reclaim_client
    client = None
    did = False
    refreshed = float(meta_get(f"library_refreshed:{account}") or 0)
    sent = 0
    for row in rows:
        still, mov, st_, new_key, new_dedup, uploaded, fav, arch, cap, old_still, old_mov, queued_at = row[:12]
        prev_motion = row[12]
        try:
            if st_ == "redate":
                if sent >= LIVE_BATCH or not (os.path.isfile(still) and os.path.isfile(mov)):
                    continue
                client = client or make_client(account)
                if _live_redate(client, account, still, mov, new_key, new_dedup, track):
                    sent += 1
                    did = True
                continue
            if st_ == "queued":
                if sent >= LIVE_BATCH:
                    continue
                if not (os.path.isfile(still) and os.path.isfile(mov)):
                    _live_fail(still, account, "One half of the Live Photo is no longer on this server")
                    continue
                skey = _live_rows(still, account)[1]
                mkey = _live_rows(mov, account)[1]
                old = _live_item(account, skey) if skey else None
                if old is None and skey:
                    if refreshed > (queued_at or 0) + 30:
                        _live_skip(still, account, "The photo is no longer in Google Photos")
                    else:
                        _live_ask_refresh(account)  # not in this server's copy of the library yet
                    continue
                if old and old[5]:
                    _live_skip(still, account, "The photo is in Google's Trash, so it is left alone")
                    continue
                oldm = _live_item(account, mkey) if mkey else None
                client = client or make_client(account)
                track["current"] = {"key": rel(still), "step": "joining", "done": 0, "total": 0}
                when = time.time()
                native = None
                if old and old[1] and not _live_ours(account, old[0]):
                    native = (skey, old[0])  # Google has the still itself as a motion photo
                else:
                    native = _live_native(client, account, still, old[0] if old else None, prev_motion)
                if native:  # a real Live Photo is in Google already: nothing to upload, only extras go
                    (key, dedup), when = native, 0
                    log(f"Live Photo {rel(still)} is in Google already as a motion photo the phone sent; GP Sync's "
                        f"extra copies will go ({account})", "info", rel(still))  # fmt: skip
                else:
                    when_ = _live_date(still, mov, _live_google_date(account, old[0]) if old else None)
                    key, dedup = _live_send(client, account, still, mov, track, when_)
                    sent += 1
                q(
                    """UPDATE live_fix SET state='uploaded', new_key=?, new_dedup=?, uploaded=?, favorite=?,
                       archived=?, caption=?, old_still=?, old_mov=?, error='', updated=?, fmt=2
                       WHERE still=? AND account=?""",
                    (key, dedup, when, int(bool(old and old[2])), int(bool(old and old[3])),
                     "" if not old or _junk_caption(old[4]) else old[4] or "",
                     old[0] if old and not old[5] and old[0] != dedup else None,
                     oldm[0] if oldm and not oldm[5] and oldm[0] != dedup else None,
                     time.time(), still, account),
                )  # fmt: skip
                if not native:
                    log(f"Live Photo {rel(still)} sent as one motion photo ({account})", "uploaded", rel(still))
                did = True
                continue
            # Uploaded: wait until Google's library shows it as a motion photo, then tidy up.
            if refreshed < (uploaded or 0) + 30:
                _live_ask_refresh(account)
                continue
            item = _live_item(account, new_dedup)
            if not item or not item[1]:
                if time.time() - (uploaded or 0) > LIVE_GIVE_UP:
                    _live_fail(still, account, "Google didn't show it as a motion photo; nothing was deleted")
                    # The video counted as sent inside it: send it on its own, so Google has it either way.
                    for table in ("files", "copies"):
                        q(f"DELETE FROM {table} WHERE path=? AND media_key=?", (mov, new_key))
                else:
                    _live_ask_refresh(account)
                continue
            client = client or make_client(account)
            gone = _live_leftovers(account, still, mov, new_key, new_dedup, old_still, old_mov)
            if prev_motion and prev_motion != new_dedup and _live_ours(account, prev_motion):
                gone.append(prev_motion)  # the JPEG copy 1.9.0-1.9.2 made
            skip = {new_key, new_dedup, *gone}
            dupes, kept = _live_same_shot(
                client, account, livephoto.still_id(still), _live_taken(account, new_dedup, old_still, prev_motion),
                _live_pixels(still), skip,
            )  # fmt: skip
            gone += [d for d, _f in dupes if d not in gone]
            fav = fav or any(f for _d, f in dupes) or any(
                (it := _live_item(account, d)) and it[2] for d in gone
            )  # fmt: skip
            gone = [d for d in dict.fromkeys(gone) if (it := _live_item(account, d)) and not it[5]]
            if gone:
                _note_removed(account, gone)
                client.api.move_remote_media_to_trash(gone)
            if kept:
                q("UPDATE live_fix SET kept=? WHERE still=? AND account=?", (", ".join(kept), still, account))
                log(f"Live Photo {rel(still)}: kept {', '.join(kept)} in Google, a copy with more pixels "
                    f"({account})", "info", rel(still))  # fmt: skip
            if fav or arch or cap:
                _restore_details(client, new_dedup, fav, arch, cap)
            for path in (still, mov):
                with contextlib.suppress(OSError):
                    fst = os.stat(path)
                    status_ = _live_rows(path, account)[0] or "uploaded"
                    _live_set_row(path, account, fst.st_size, fst.st_mtime, status_ if status_ in DONE else "uploaded",
                                  new_key)  # fmt: skip
            q("UPDATE live_fix SET state='done', error='', updated=?, fmt=2 WHERE still=? AND account=?",
              (time.time(), still, account))  # fmt: skip
            log(f"Live Photo {rel(still)} is a motion photo now; its old still and video went to Google's Trash "
                f"({account})", "info", rel(still))  # fmt: skip
            did = True
        except livephoto.Unsupported as e:  # nothing was changed in Google
            _live_skip(still, account, str(e))
        except Exception as e:
            if outage_kind(e):
                track["error"] = f"{type(e).__name__}: {e}"[:300]
                return did
            _live_fail(still, account, f"{type(e).__name__}: {e}")
            did = True
    track["current"] = None
    if did:
        notify_change()
    return did


def live_summary():
    """Live Photos per account: how many are motion photos, waiting for Google, to do, or failed."""
    out = {}
    for account, st_, n in q("SELECT account, state, COUNT(*) FROM live_fix GROUP BY account, state"):
        counts = out.setdefault(account, {"done": 0, "queued": 0, "uploaded": 0, "failed": 0, "skipped": 0})
        counts["queued" if st_ == "redate" else st_] = counts.get("queued" if st_ == "redate" else st_, 0) + n
    return out


def live_retry(account=None):
    """Try failed Live Photos again."""
    n = q("UPDATE live_fix SET state='queued', error='' WHERE state='failed' AND (? IS NULL OR account=?) RETURNING 1",
          (account, account))  # fmt: skip
    _live_broken.clear()
    reclaim_wake.set()
    return {"queued": len(n)}


def downloads_report(account="", limit=500):
    """Copies kept on this server, per account, newest first."""
    totals = {}
    for acc, kind, n, b in q("SELECT account, kind, COUNT(*), SUM(size) FROM downloads GROUP BY account, kind"):
        t = totals.setdefault(acc, {"photos": 0, "videos": 0, "bytes": 0})
        t["videos" if kind == "video" else "photos"] += n
        t["bytes"] += b or 0
    rows = q(
        """SELECT id, account, name, kind, size, taken, added FROM downloads WHERE (? = '' OR account = ?)
           ORDER BY added DESC LIMIT ?""",
        (account, account, int(limit)),
    )
    return {
        "folder": str(downloads.DOWNLOADS_DIR),
        "accounts": totals,
        "items": [dict(zip(("id", "account", "name", "kind", "size", "taken", "added"), r, strict=True)) for r in rows],
    }


def downloads_delete(ids=None, account=None):
    """Delete kept copies (by id, or all of one account). Never touches Google."""
    if ids:
        rows = q(
            "SELECT id, path FROM downloads WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps([int(i) for i in ids]),),
        )
    elif account:
        rows = q("SELECT id, path FROM downloads WHERE account=?", (account,))
    else:
        rows = []
    for i, path in rows:
        with contextlib.suppress(OSError):
            Path(path).unlink()
        q("DELETE FROM downloads WHERE id=?", (i,))
    return {"deleted": len(rows)}


def download_path(i):
    """The file of one kept copy, if it is still there."""
    rows = q("SELECT path FROM downloads WHERE id=?", (int(i),))
    p = Path(rows[0][0]) if rows else None
    return p if p and p.is_file() and downloads.DOWNLOADS_DIR in p.parents else None


def _note_removed(account, keys):
    """GP Sync itself trashed or deleted these items in Google (they are never "deleted by you")."""
    now = time.time()
    qmany(
        "INSERT OR IGNORE INTO gone_removed (account, key, time) VALUES (?,?,?)", [(account, k, now) for k in keys if k]
    )


def date_facts(path, size, mtime):
    """Whether a file keeps its own date: 1 yes, 0 no, None can't tell. Checked again when it changes."""
    rows = sq("SELECT size, mtime, inside FROM media_dates WHERE path=?", (path,))
    if rows and rows[0][0] == size and rows[0][1] == mtime:
        return rows[0][2]
    inside = media.has_date(path)
    inside = None if inside is None else int(inside)
    sq(
        """INSERT INTO media_dates (path, size, mtime, inside, updated) VALUES (?,?,?,?,?)
           ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, inside=excluded.inside,
           sha1=NULL, updated=excluded.updated""",
        (path, size, mtime, inside, time.time()),
    )
    return inside
