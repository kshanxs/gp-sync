"""Dates: find each file's real date (from the file, its source app or an estimate) and fix it in Google."""

import bisect
import collections
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import cache
import livephoto
import media
import provenance
from albums import _b64_hash, add_to_album, album_add, album_name
from config import MEDIA, VIDEO_EXTS, ext, rel
from google_accounts import accounts, folder_targets
from google_library import (
    _delete_in_google,
    _library_rows,
    _library_stamp,
    _main_account,
    _reclaim_client,
    _refreshing,
    _reupload,
    _seconds,
    outage_kind,
    reclaim_wake,
)
from live_photos import _live_part, _live_video_of, date_facts
from reclaim import _restore_details
from settings import clean_folder, get_settings
from snap_memories import (
    _EFFECTIVE,
    DATE_SLACK,
    SOURCE_BATCH,
    _snap,
    _snap_links,
    _snap_lookalikes,
    _snap_replaces,
    snapchat_time,
)
from store import STATS, log, meta_get, notify_change, q, sq, state, stats_lock


def backed_folders():
    """Top folders that are backed up, or None when none are yet (then everything is shown)."""
    tops = {t for t, a in folder_targets().items() if a}
    return tops or None


IDLE_PHASES = ("idle", "setup", "scheduled", "paused")


SAME_SIZE_HASHES = 50  # at most this many same-size files are fingerprinted to find copies of one file
dates_state = collections.defaultdict(lambda: {"current": None, "error": ""})  # per account
_dates_checked = {}  # path -> when this file was last tried
_dates_checked_lock = threading.Lock()


def remember_sha1(path, sha1hex):
    sq("UPDATE media_dates SET sha1=? WHERE path=?", (sha1hex, path))


def dates_some(limit=300):
    """While idle: check which files keep their own date and where they came from, and fingerprint
    the ones without a date (and same-size files) so identical copies are known. Only folders that
    are backed up are looked at. Returns how much was done."""
    known = {p: (s, m) for p, s, m in sq("SELECT path, size, mtime FROM media_dates")}
    known_src = {p: (s, m) for p, s, m in sq("SELECT path, size, mtime FROM provenance")}
    backed = backed_folders()
    n = 0
    sources_changed = False
    for name, _video, size, _added, _backed, mtime in list(state.get("index") or []):
        if backed is not None and name.split("/", 1)[0] not in backed:
            continue
        path = str(MEDIA / name)
        if path in _snap["paths"]:
            continue  # Snapchat memories have their date inside and are handled on the Snapchat page
        dated, sourced = known.get(path) == (size, mtime), known_src.get(path) == (size, mtime)
        if dated and sourced:
            continue
        if n >= limit or state["phase"] not in IDLE_PHASES:
            break
        if not dated:
            date_facts(path, size, mtime)
            n += 1
        if not sourced:
            source_facts(path, size, mtime)
            sources_changed = True
            n += 1
    if sources_changed:
        refresh_estimates()
    for path, size in sq("SELECT path, size FROM media_dates WHERE inside=0 AND sha1 IS NULL"):
        if n >= limit or state["phase"] not in IDLE_PHASES:
            break
        try:
            digest = media.sha1_file(path).hex()
        except OSError:
            continue
        remember_sha1(path, digest)
        same_content(path, size, digest)
        n += 10
    return n


def same_content(path, size, sha1hex, fingerprint=True):
    """Other files here with exactly the same content, as {path: modified time}."""
    out = dict(q("SELECT path, mtime FROM files WHERE sha1=? AND path!=?", (sha1hex, path)))
    for p, m in sq("SELECT path, mtime FROM media_dates WHERE sha1=? AND path!=?", (sha1hex, path)):
        out.setdefault(p, m)
    if not fingerprint:
        return out
    hashed = 0  # files not fingerprinted yet can only be copies if they have the same size
    for name, _video, s, _added, _backed, m in list(state.get("index") or []):
        p = str(MEDIA / name)
        if s != size or p == path or p in out:
            continue
        if hashed >= SAME_SIZE_HASHES:
            break
        date_facts(p, s, m)
        row = sq("SELECT sha1 FROM media_dates WHERE path=?", (p,))
        digest = row[0][0] if row and row[0][0] else None
        if digest is None:
            try:
                digest = media.sha1_file(p).hex()
            except OSError:
                continue
            remember_sha1(p, digest)
            hashed += 1
        if digest == sha1hex:
            out[p] = m
    return out


# Learned from your own files: an undated file is dated by the dated files around it in its folder.
# - In a numbered run (IMG_1203, IMG_1204…) it sits between two dated files taken close together.
# - Files copied with it (file times within LEARN_WINDOW) all moved from their real date by the same
#   amount (a copy, a phone change): it moved by that amount too.
# The dated files' dates are the ones Google read from inside them. A guess is used only when the
# files around it agree; otherwise the next source (the earliest copy, the file's time) is used.
LEARN_RUN_SPAN = 2 * 86400  # the two neighbours in a numbered run were taken at most this far apart
LEARN_RUN_GAP = 2  # an end of a run: the nearest dated file is at most this many numbers away
LEARN_WINDOW = 12 * 3600  # files copied with it: file times this close
LEARN_AGREE = 600  # …whose shifts from their real dates agree this closely (seconds)
LEARN_MIN = 3  # …and at least this many of them
_learned_cache = [None, {}]


def _run_key(path):
    """(folder, name before the number, extension, number) for a numbered file name, else None.
    Long numbers are dates or IDs, not a camera's counter; " (2)" and "-01" copy marks are dropped."""
    folder, name = os.path.split(path)
    stem, dot, extn = name.rpartition(".")
    stem = re.sub(r"(?: \(\d+\)|-0\d)$", "", stem if dot else name)
    m = re.fullmatch(r"(.*?)(\d{1,6})", stem)
    return (folder, m[1].lower(), extn.lower(), int(m[2])) if m else None


def learned_dates():
    """path -> (date, why) for undated files the dated files around them date with confidence.
    Worked out again only when the files or the library lists change."""
    accs = [a for a, _ in accounts()]
    stamp = (
        sq("SELECT COUNT(*), SUM(mtime), SUM(inside) FROM media_dates")[0],
        q("SELECT COUNT(*), MAX(updated) FROM files")[0],
        tuple(_library_stamp(a) for a in accs),
    )
    if _learned_cache[0] == stamp:
        return _learned_cache[1]
    by_key, by_dedup = {}, {}  # the date Google read from inside each file, by its item and checksum
    for a in accs:
        for key, dedup, utc in _library_rows(a, "SELECT media_key, dedup_key, utc_timestamp FROM remote_media") or []:
            if utc:
                by_key[key] = _seconds(utc)
                by_dedup[dedup] = min(_seconds(utc), by_dedup.get(dedup, _seconds(utc)))
    sent = {p: (k, h) for p, k, h in q("SELECT path, media_key, sha1 FROM files WHERE status IN ('uploaded','exists')")}
    dated, undated = [], []
    for path, mtime, sha1, inside in sq("SELECT path, mtime, sha1, inside FROM media_dates"):
        if inside == 0:
            undated.append((path, mtime))
            continue
        key, h = sent.get(path, ("", ""))
        h = sha1 or h
        when = by_key.get(key) or (by_dedup.get(_b64_hash(bytes.fromhex(h))) if h else None)
        if inside and mtime and when:
            dated.append((path, mtime, when))
    runs, by_folder = {}, {}
    for path, mtime, when in dated:
        k = _run_key(path)
        if k:
            runs.setdefault(k[:3], []).append((k[3], when, os.path.basename(path)))
        by_folder.setdefault(os.path.dirname(path), []).append((mtime, when - mtime))
    for v in runs.values():
        v.sort()
    for v in by_folder.values():
        v.sort()
    now = time.time()
    found = {}
    for path, mtime in undated:
        guess = _from_run(runs, path) or _from_shift(by_folder, path, mtime)
        if guess and 0 < guess[0] <= now and (not mtime or guess[0] <= mtime + LEARN_AGREE):
            found[path] = guess  # never after the file reached this server
    _learned_cache[:] = [stamp, found]
    return found


def _from_run(runs, path):
    k = _run_key(path)
    run = runs.get(k[:3]) if k else None
    if not run:
        return None
    n = k[3]
    i = bisect.bisect_left(run, (n,))
    lo = run[i - 1] if i > 0 else None
    hi = run[i] if i < len(run) else None
    if lo and hi and lo[0] < n < hi[0] and 0 <= hi[1] - lo[1] <= LEARN_RUN_SPAN:
        when = lo[1] + (hi[1] - lo[1]) * (n - lo[0]) / (hi[0] - lo[0])
        return when, f"between {lo[2]} and {hi[2]}"
    only = lo if lo and not hi else hi if hi and not lo else None
    if only and abs(only[0] - n) <= LEARN_RUN_GAP:
        return only[1], f"next to {only[2]}"
    return None


def _from_shift(by_folder, path, mtime):
    near = by_folder.get(os.path.dirname(path))
    if not near or not mtime:
        return None
    i = bisect.bisect_left(near, (mtime - LEARN_WINDOW,))
    shifts = []
    while i < len(near) and near[i][0] <= mtime + LEARN_WINDOW:
        shifts.append(near[i][1])
        i += 1
    if len(shifts) < LEARN_MIN or max(shifts) - min(shifts) > LEARN_AGREE:
        return None
    shifts.sort()
    return mtime + shifts[len(shifts) // 2], f"like {len(shifts)} dated files copied with it"


def best_date_facts():
    """What best_date looks up for every file, read once for a whole list (Fix dates lists hundreds:
    asking per file took seconds)."""
    by_path, by_sha = {}, {}
    for path, sha1, manual in sq("SELECT path, sha1, manual FROM media_dates WHERE manual IS NOT NULL"):
        by_path[path] = min(manual, by_path.get(path, manual))
        if sha1:
            by_sha[sha1] = min(manual, by_sha.get(sha1, manual))
    est = {p: e for p, e in sq(f"SELECT path, est_date FROM provenance WHERE {_EFFECTIVE}='snapchat'") if e}
    snap = {**_snap_links(), "looks": _snap_lookalikes()}
    return {"manual_path": by_path, "manual_sha": by_sha, "est": est, "snap": snap, "learned": learned_dates(),
            "settings": get_settings()}  # fmt: skip


def best_date(path, size, mtime, sha1hex, fingerprint=True, facts=None):
    """(date to give Google, where it comes from) for a file with no date of its own: a date the
    user picked ("manual"), the moment of the Snapchat memory it is a copy of ("snapchat"), a date
    in the file name ("filename", e.g. WhatsApp's IMG-20240504-WA0001), the date the dated files
    around it give ("learned", see learned_dates), the estimated save date of a Snapchat item
    ("estimated"), the earliest identical copy here ("copy"), or the file's own time ("file")."""
    if facts is not None:  # read once for a whole list (best_date_facts)
        known = [
            m for m in (facts["manual_path"].get(path), facts["manual_sha"].get(sha1hex) if sha1hex else None) if m
        ]
        picked = [(min(known),)] if known else None
    elif sha1hex:
        picked = sq(
            "SELECT MIN(manual) FROM media_dates WHERE (path=? OR sha1=?) AND manual IS NOT NULL", (path, sha1hex)
        )
    else:
        picked = sq("SELECT manual FROM media_dates WHERE path=? AND manual IS NOT NULL", (path,))
    if picked and picked[0][0]:
        return float(picked[0][0]), "manual"
    # A Live Photo's video records when it was taken, to the second.
    if (mov := _live_video_of(path)) and (taken := livephoto.video_date(mov)) is not None:
        return taken, "video"
    if (snap := snapchat_time(path, sha1hex, facts["snap"] if facts is not None else None)) is not None:
        return snap, "snapchat"
    st = facts["settings"] if facts is not None else get_settings()
    named = provenance.name_date(path, st["tz_offset_min"])
    if named is not None and named <= time.time() + 86400:
        return named, "filename"
    # Learned from the dated files around it: right within an hour for 99.6% of dated files when
    # tried on a real library, so it comes before the Snapchat save-date estimate (days off).
    learned = (facts["learned"] if facts is not None else learned_dates()).get(path)
    if learned:
        return float(learned[0]), "learned"
    est = (
        (facts["est"].get(path) if facts is not None else estimated_date(path))
        if st["sources"]["estimate_dates"]
        else None
    )
    if est is not None:
        return float(est), "estimated"
    if sha1hex:
        times = [m for m in same_content(path, size, sha1hex, fingerprint).values() if m]
        if times and min(times) < mtime - 1:
            return float(min(times)), "copy"
    return float(mtime), "file"


def undated_paths():
    return {p for (p,) in sq("SELECT path FROM media_dates WHERE inside=0")}


def undated_album_step(make_client=None):
    """Put uploaded files without a date of their own in their album (Settings, Albums). Waits
    until the user has seen the choice. Returns True if anything was added."""
    cfg = get_settings()["undated"]
    if not cfg["album"] or not cfg["asked"]:
        return False
    # Items saved from an app that has an album of its own (Sources) go there instead.
    undated = undated_paths() - own_album_paths()
    if not undated:
        return False
    # Done is per file and account: counting paths alone missed new files when older entries
    # were no longer undated, and copies in a folder's other accounts.
    done = {(p, a) for p, a in sq("SELECT path, account FROM undated_album WHERE album=?", (cfg["name"],))}
    rows = q(
        """SELECT path, account, media_key FROM files WHERE status IN ('uploaded','exists') AND media_key != ''
           AND path IN (SELECT value FROM json_each(?))
           UNION ALL SELECT path, account, media_key FROM copies WHERE status IN ('uploaded','exists')
           AND media_key != '' AND path IN (SELECT value FROM json_each(?))""",
        (json.dumps(sorted(undated)),) * 2,
    )
    accs = dict(accounts())
    todo = collections.defaultdict(list)
    for path, account, key in rows:
        account = _main_account(account)
        if account in accs and key and (path, account) not in done:
            todo[account].append((path, key))
    did = False
    for account, items in todo.items():
        client = (make_client or _reclaim_client)(account)
        for i in range(0, min(len(items), 1000), 100):
            chunk = items[i : i + 100]
            added, _left_out, ok = album_add(client, account, cfg["name"], chunk)
            for path in added:
                sq("INSERT OR REPLACE INTO undated_album VALUES (?,?,?)", (path, account, cfg["name"]))
            did = did or bool(added)
            if not ok:
                return did
    return did


def _google_dates(account, dedups):
    """Google's date for each dedup key, from the account's library list (if it has been read)."""
    out = {}
    keys = list(dedups)
    for i in range(0, len(keys), 500):
        part = keys[i : i + 500]
        rows = _library_rows(
            account,
            f"""SELECT dedup_key, utc_timestamp, is_favorite, is_archived, caption, media_key FROM remote_media
                WHERE dedup_key IN ({",".join("?" * len(part))}) AND COALESCE(trash_timestamp, 0) = 0
                ORDER BY is_canonical""",
            part,
        )
        for dedup, ts, fav, arch, cap, key in rows or []:
            out[dedup] = (_seconds(ts), fav, arch, cap, key)
    return out


def _known_google_date(listed, refreshed, updated, status_, sent):
    """Return the date and evidence; an old file mtime alone is not a known Google date."""
    if listed and refreshed > (updated or 0):
        return listed[0], "google"
    if status_ == "uploaded" and sent is not None:
        return float(sent), "sent"
    if status_ == "exists" and listed:
        return listed[0], "google"
    return None, "unknown"


def dates_report(account):
    """Uploaded files with no date of their own: the date Google has, the date they should have,
    and the progress of fixing them."""
    account = account or _main_account("")
    refreshed = float(meta_get(f"library_refreshed:{account}") or 0)
    facts = {
        p: r
        for p, *r in sq(
            "SELECT path, sha1, manual, sent, fix, error, previous_google, previous_google_source "
            "FROM media_dates WHERE inside=0"
        )
    }
    first = _main_account("")
    rows = [
        r
        for r in q(
            """SELECT path, size, mtime, status, media_key, account, updated, sha1 FROM files
               WHERE status IN ('uploaded','exists') AND path IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(facts)),),
        )
        if (r[5] or first) == account
    ]
    # A Live Photo is in Google as one motion photo: its date is that item's, not the bare still's.
    motion = dict(q("SELECT still, new_dedup FROM live_fix WHERE account=? AND state IN ('done', 'uploaded', "
                    "'redate') AND new_dedup IS NOT NULL", (account,)))  # fmt: skip
    google = _google_dates(
        account,
        {_b64_hash(bytes.fromhex(r[7] or facts[r[0]][0])) for r in rows if r[7] or facts[r[0]][0]}
        | set(motion.values()),
    )
    # Identical copies are one item in Google: list it once (the copy being fixed, else the uploaded one).
    rows.sort(key=lambda r: (not facts[r[0]][3], r[3] != "uploaded", r[0]))
    seen = set()
    items = []
    known = best_date_facts()
    for path, size, mtime, status_, key, _acc, updated, sha1 in rows:
        sha1 = sha1 or facts[path][0] or ""
        if sha1 and sha1 in seen:
            continue
        seen.add(sha1)
        _, manual, sent, fix, error, previous_google, previous_source = facts[path]
        listed = google.get(motion[path]) if path in motion else (
            google.get(_b64_hash(bytes.fromhex(sha1))) if sha1 else None
        )  # fmt: skip
        in_google, google_source = _known_google_date(listed, refreshed, updated, status_, sent)
        if listed and (not key or refreshed > (updated or 0)):
            key = listed[4] or key
        best, source = best_date(path, size, mtime, sha1, fingerprint=False, facts=known)
        if source not in ("manual", "filename") and in_google is not None and in_google < best - DATE_SLACK:
            # A file is copied here after it was taken, never before: an earlier date in Google
            # (from the phone's own backup, say) is closer to the truth than our file times.
            best, source = in_google, "google"
        items.append(
            {
                "name": rel(path),
                "kind": "video" if ext(path) in VIDEO_EXTS else "photo",
                "size": size,
                "google": in_google,
                "google_source": google_source,
                "previous_google": previous_google,
                "previous_google_source": previous_source or "unknown",
                "best": best,
                "source": source,
                # Why a learned date: "between IMG_1203.jpg and IMG_1210.jpg", "like 12 dated files…".
                "why": known["learned"].get(path, (0, ""))[1] if source == "learned" else "",
                "manual": manual,
                "wrong": in_google is not None and abs(in_google - best) > DATE_SLACK,
                "fix": fix or "",
                "error": error or "",
                "google_url": (
                    f"https://photos.google.com/photo/{urllib.parse.quote(str(key), safe='')}" if key else ""
                ),
            }
        )
    order = {"waiting": 0, "in_google": 0, "failed": 1}
    items.sort(key=lambda i: (order.get(i["fix"], 2), not i["wrong"], -(i["best"] or 0)))
    cfg = get_settings()["undated"]
    return {
        "account": account,
        "accounts": [a for a, _ in accounts()],
        "refreshed": refreshed or None,
        "refreshing": account in _refreshing,
        "paused": dates_paused(account),
        "items": items,
        "undated": len(items),
        "wrong": sum(i["wrong"] for i in items),
        "waiting": sum(i["fix"] in ("waiting", "in_google") for i in items),
        "fixed": sum(i["fix"] == "done" for i in items),
        "checked": sq("SELECT COUNT(*) FROM media_dates")[0][0],
        "album": cfg["name"] if cfg["album"] else "",
        "current": dates_state[account]["current"],
        "error": dates_state[account]["error"],
    }


def _date_target(name):
    """The files row for a dashboard file name, if it is an uploaded file with no date of its own."""
    path = str(MEDIA / name)
    if not clean_folder(name) or not q("SELECT 1 FROM files WHERE path=? AND status IN ('uploaded','exists')", (path,)):
        return None
    return path if sq("SELECT 1 FROM media_dates WHERE path=? AND inside=0", (path,)) else None


def dates_set(name, when):
    """Use the date the user picked (unix seconds), or None to go back to the automatic one."""
    path = _date_target(name)
    if not path:
        raise ValueError("Only uploaded files without a date of their own can get one")
    if when is not None:
        when = float(when)
        if not 0 < when < time.time() + 86400:
            raise ValueError("Pick a date in the past")
    sq("UPDATE media_dates SET manual=? WHERE path=?", (when, path))
    return {"ok": True}


def dates_fix(names):
    """Queue these files to be replaced in Google Photos with the right date."""
    n = 0
    for name in names:
        path = _date_target(name)
        if not path:
            continue
        sha1, account, status_, updated = q("SELECT sha1, account, status, updated FROM files WHERE path=?", (path,))[0]
        sha1 = sha1 or (sq("SELECT sha1 FROM media_dates WHERE path=?", (path,)) or [[None]])[0][0]
        if not sha1:
            sha1 = media.sha1_file(path).hex()
            remember_sha1(path, sha1)
        if _snap_replaces(sha1):
            continue  # the Snapchat page puts the memory in its place, with Snapchat's date
        # Favourite, archive and caption are read now: they are gone once Google's copy is deleted.
        found = _google_dates(_main_account(account), [_b64_hash(bytes.fromhex(sha1))]).get(
            _b64_hash(bytes.fromhex(sha1))
        )
        _, fav, arch, cap, _key = found or (0, 0, 0, "", "")
        sent, fix, previous, previous_source = sq(
            "SELECT sent, fix, previous_google, previous_google_source FROM media_dates WHERE path=?", (path,)
        )[0]
        refreshed = float(meta_get(f"library_refreshed:{_main_account(account)}") or 0)
        before, before_source = _known_google_date(found, refreshed, updated, status_, sent)
        if fix in ("waiting", "in_google", "failed"):
            before, before_source = previous, previous_source
        sq(
            """UPDATE media_dates SET fix='waiting', error='', sha1=?, favorite=?, archived=?, caption=?,
               previous_google=?, previous_google_source=?
               WHERE path=?""",
            (sha1, int(bool(fav)), int(bool(arch)), cap or "", before, before_source, path),
        )
        with _dates_checked_lock:
            _dates_checked.pop(path, None)
        n += 1
    reclaim_wake.set()
    return {"queued": n}


def dates_cancel(names):
    n = 0
    for name in names:
        path = str(MEDIA / name)
        if sq("SELECT 1 FROM media_dates WHERE path=? AND fix IN ('waiting','in_google','failed')", (path,)):
            sq("UPDATE media_dates SET fix=NULL, error='' WHERE path=?", (path,))
            n += 1
    return {"cancelled": n}


def dates_recheck(account, names=None):
    """Request an immediate check of selected waiting files, or all waiting files for an account."""
    if account not in dict(accounts()):
        raise ValueError("unknown account")
    waiting = {p for (p,) in sq("SELECT path FROM media_dates WHERE fix IN ('waiting','in_google')")}
    if names is not None:
        waiting &= {str(MEDIA / name) for name in names if clean_folder(name)}
    rows = q(
        """SELECT path, account FROM files WHERE status IN ('uploaded','exists')
           AND path IN (SELECT value FROM json_each(?))""",
        (json.dumps(sorted(waiting)),),
    )
    first = _main_account("")
    paths = [path for path, owner in rows if (owner or first) == account]
    with _dates_checked_lock:
        for path in paths:
            _dates_checked.pop(path, None)
    if paths:
        reclaim_wake.set()
    return {"queued": len(paths)}


def _set_fix(path, fix, error=""):
    sq("UPDATE media_dates SET fix=?, error=? WHERE path=?", (fix, error, path))
    notify_change()


def dates_paused(account):
    """The user paused Fix dates for this account: nothing more is deleted and uploaded again."""
    return meta_get(f"dates_paused:{account}") == "1"


def datefix_step(make_client=None, only=None):
    """Replace queued files in Google Photos with the right date: Google's copy is deleted (once the
    file here is checked to be the same) and the file uploaded again. A file Google still has is
    tried again after 2 minutes. `only`: just this account's files. Returns True if one was uploaded."""
    make_client = make_client or _reclaim_client
    rows = sq("SELECT path, sha1, favorite, archived, caption FROM media_dates WHERE fix IN ('waiting','in_google')")
    now = time.time()
    did = False
    for path, sha1, fav, arch, cap in rows:
        found = q("SELECT size, mtime, account FROM files WHERE path=? AND status IN ('uploaded','exists')", (path,))
        account = _main_account(found[0][2]) if found else ""
        if only is not None and account != only:
            continue  # another account's worker does it
        if dates_paused(account):
            continue
        with _dates_checked_lock:
            if now - _dates_checked.get(path, 0) < 100:
                continue
            _dates_checked[path] = now
        if not found or not sha1:
            _set_fix(path, "failed", "This file isn't on the server any more")
            continue
        if _live_part(path):  # sent inside one motion photo: uploading this half alone would split it
            _set_fix(path, "failed", "Part of a Live Photo: it is in Google inside one motion photo, so it "
                                     "isn't uploaded again on its own")  # fmt: skip
            continue
        size, mtime, _account = found[0]
        track = dates_state[account]
        name = rel(path)
        try:
            client = make_client(account)
            digest = bytes.fromhex(sha1)
            # Google's copy is replaced only when the file here is exactly what was uploaded.
            if media.sha1_file(path) != digest:
                _set_fix(path, "failed", "The file here changed after it was uploaded")
                continue
            if client.api.find_remote_media_by_hash(digest):
                track["current"] = {"key": name, "step": "deleting", "done": 0, "total": size}
                if not _delete_in_google(client, _b64_hash(digest)):
                    _set_fix(path, "in_google", "Google hasn't deleted it yet: trying again soon")
                    continue
                log(
                    f"Deleted {name} in Google Photos ({account}) to upload it again with the right date",
                    "deleted",
                    name,
                )
            when = best_date(path, size, mtime, sha1, fingerprint=False)[0]
            track["current"] = {"key": name, "step": "uploading", "done": 0, "total": size}
            key = _reupload(client, Path(path), _b64_hash(digest), size, name, track, when=when)
            if key is None:
                _set_fix(path, "in_google", "Google still has it: trying again soon")
                continue
            _restore_details(client, _b64_hash(digest), fav, arch, cap)
            q("UPDATE files SET media_key=?, status='uploaded', updated=? WHERE path=?", (key, time.time(), path))
            sq("UPDATE media_dates SET fix='done', error='', sent=? WHERE path=?", (int(when), path))
            sq("DELETE FROM undated_album WHERE path=? AND account=?", (path, account))  # added again
            if (album := album_name(path, get_settings()["albums"])) is not None:
                add_to_album(client, account, album, [key])
            track["error"] = ""
            log(
                f"Fixed the date of {name}: re-uploaded dated {time.strftime('%Y-%m-%d %H:%M', time.gmtime(when))} UTC",
                "fixed",
                name,
            )
            did = True
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"[:300]
            print(f"Fix dates: {name}: {msg}", file=sys.stderr, flush=True)
            if outage := outage_kind(e):
                track["error"] = outage
                return did
            sq("UPDATE media_dates SET error=? WHERE path=?", (msg, path))  # tried again in 2 minutes
        finally:
            track["current"] = None
    return did


sources_state = {"error": "", "needs_library": False}
SOURCE_STEP_LIMIT = 300  # Google calls per step at most; the worker comes back a second later


def source_facts(path, size, mtime):
    """Detect where a file came from (again when it changed). The user's decision is kept."""
    rows = sq("SELECT size, mtime FROM provenance WHERE path=?", (path,))
    if rows and rows[0][0] == size and rows[0][1] == mtime:
        return False
    info = provenance.detect(path)
    sq(
        """INSERT INTO provenance (path, size, mtime, source, app, device, app_version, os_version, taken,
                                   confidence, reasons, updated)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, source=excluded.source,
           app=excluded.app, device=excluded.device, app_version=excluded.app_version,
           os_version=excluded.os_version, taken=excluded.taken, confidence=excluded.confidence,
           reasons=excluded.reasons, updated=excluded.updated""",
        (path, size, mtime, info["source"], info["app"], info["device"], info["app_version"], info["os_version"],
         info["taken"], info["confidence"], json.dumps(info["reasons"]), time.time()),
    )  # fmt: skip
    return True


def refresh_estimates():
    """Place Snapchat saves in time with the camera photos taken on the same iOS versions."""
    rows = sq("SELECT path, source, device, os_version, taken, app_version, mtime FROM provenance")
    camera = [(d, o, t) for _p, s, d, o, t, _a, _m in rows if s == provenance.CAMERA and o and t]
    snaps = [(p, a, d, o, m) for p, s, d, o, _t, a, m in rows if s == "snapchat" and a and o]
    found = provenance.estimate_snapchat_dates(snaps, camera)
    with stats_lock:
        STATS.execute("UPDATE provenance SET est_date=NULL, est_lo=NULL, est_hi=NULL, est_reason=NULL")
        for path, e in found.items():
            STATS.execute(
                "UPDATE provenance SET est_date=?, est_lo=?, est_hi=?, est_reason=? WHERE path=?",
                (e["date"], e["lo"], e["hi"], e["reason"], path),
            )
        STATS.commit()
    cache.bump()
    return len(found)


def _is_snap(path):
    return bool(sq(f"SELECT 1 FROM provenance WHERE path=? AND {_EFFECTIVE}='snapchat'", (path,)))


def estimated_date(path):
    """The estimated save date of a file that is (still) labelled Snapchat, or None."""
    rows = sq(f"SELECT est_date FROM provenance WHERE path=? AND {_EFFECTIVE}='snapchat'", (path,))
    return float(rows[0][0]) if rows and rows[0][0] else None


def own_album_paths():
    """Files whose app has an album of its own turned on (they skip the "Date unknown" album)."""
    cfg = get_settings()["sources"]
    with_album = [s for s in provenance.APP_SOURCES if cfg[s]["album"]]
    if not cfg["asked"] or not with_album:
        return set()
    marks = ",".join("?" * len(with_album))
    return {p for (p,) in sq(f"SELECT path FROM provenance WHERE {_EFFECTIVE} IN ({marks})", with_album)}


def _caption_for(source, est_date=None, est_lo=None, est_hi=None):
    label = {"app_export": "Saved from an app", "screenshot": "Screenshot"}.get(
        source, f"Saved from {provenance.LABELS.get(source, source)}"
    )
    if est_date:
        days = max(1, round(((est_hi or est_date) - (est_lo or est_date)) / 2 / 86400))
        label += f" · around {time.strftime('%-d %b %Y', time.gmtime(est_date))} ± {days} day{'s' * (days != 1)}"
    return label


def _source_targets(cfg):
    """What should be true in Google for each labelled, uploaded file:
    {account: [(path, media key, dedup key, album or "", archive, caption or None, row)]}."""
    rows = sq(
        f"""SELECT path, {_EFFECTIVE}, album, archived, captioned, est_date, est_lo, est_hi FROM provenance
            WHERE {_EFFECTIVE} IN ({",".join("?" * len(provenance.APP_SOURCES))})
            OR archived=1 OR captioned IS NOT NULL OR album IS NOT NULL""",
        provenance.APP_SOURCES,
    )
    if not rows:
        return {}
    files = {
        p: (a, k, h)
        for p, a, k, h in q(
            """SELECT path, account, media_key, sha1 FROM files WHERE status IN ('uploaded','exists')
               AND media_key != '' AND path IN (SELECT value FROM json_each(?))""",
            (json.dumps([r[0] for r in rows]),),
        )
    }
    accs = dict(accounts())
    out = collections.defaultdict(list)
    for path, source, album, archived, captioned, est, lo, hi in rows:
        if path not in files:
            continue  # not in Google yet
        account, key, sha1 = files[path]
        account = _main_account(account)
        if account not in accs:
            continue
        s = cfg.get(source) if source in provenance.APP_SOURCES else None
        want_album = s["album_name"] if s and s["album"] else ""
        want_archive = bool(s and s["archive"])
        want_caption = _caption_for(source, est, lo, hi) if s and s["caption"] else None
        dedup = _b64_hash(bytes.fromhex(sha1)) if sha1 else ""
        out[account].append((path, key, dedup, want_album, want_archive, want_caption, (album, archived, captioned)))
    return out


def sources_step(make_client=None):
    """Bring Google in line with the Sources settings: albums, archive and captions for items
    saved from apps, undone when turned off. Returns True if anything was done."""
    cfg = get_settings()["sources"]
    if not cfg["asked"]:
        return False
    targets = _source_targets(cfg)
    did, calls = False, 0
    sources_state["needs_library"] = False
    for account, items in targets.items():
        client = None

        def api(account=account):
            nonlocal client
            client = client or (make_client or _reclaim_client)(account)
            return client

        try:
            # Albums: add to the app's album once (a renamed album gets them again).
            by_album = collections.defaultdict(list)
            for path, key, _d, want_album, _a, _c, (album, _ar, _cap) in items:
                if want_album and album != want_album:
                    by_album[want_album].append((path, key))
            for name, todo in by_album.items():
                for i in range(0, len(todo), SOURCE_BATCH):
                    if calls >= SOURCE_STEP_LIMIT:
                        return True
                    chunk = todo[i : i + SOURCE_BATCH]
                    calls += 1
                    added, _left_out, ok = album_add(api(), account, name, chunk)
                    _set_sources("album", name, added)
                    did = did or bool(added)
                    if not ok:
                        sources_state["error"] = f"Could not add to the album {name}"
                        break
            # Archive and unarchive (needs the file's fingerprint, made while idle).
            for want in (True, False):
                todo = [
                    (p, d) for p, _k, d, _al, wa, _c, (_a, ar, _cp) in items if d and wa == want and bool(ar) != want
                ]
                for i in range(0, len(todo), SOURCE_BATCH):
                    if calls >= SOURCE_STEP_LIMIT:
                        return True
                    chunk = todo[i : i + SOURCE_BATCH]
                    calls += 1
                    api().api.set_archived([d for _, d in chunk], want)
                    _set_sources("archived", int(want), [p for p, _ in chunk])
                    did = True
            # Captions: only where Google has none (or still ours), read from the library list.
            pending = [it for it in items if it[2] and (it[5] or None) != _ours(it[6][2])]
            if pending:
                google = _google_dates(account, [it[2] for it in pending])
                for path, _k, dedup, _al, _wa, want_caption, (_a, _ar, captioned) in pending:
                    listed = google.get(dedup)
                    if listed is None:
                        sources_state["needs_library"] = True  # unknown whether it has its own caption
                        continue
                    current = listed[3] or ""
                    if current and current != _ours(captioned):
                        if want_caption and captioned != "-":
                            _set_sources("captioned", "-", [path])  # the user's own caption stays
                        elif not want_caption and captioned:
                            _set_sources("captioned", None, [path])
                        continue
                    if calls >= SOURCE_STEP_LIMIT:
                        return True
                    calls += 1
                    api().api.set_item_caption(dedup_key=dedup, caption=want_caption or "")
                    _set_sources("captioned", want_caption, [path])
                    did = True
            sources_state["error"] = ""
        except Exception as e:
            msg = outage_kind(e) or f"{type(e).__name__}: {e}"[:300]
            sources_state["error"] = msg
            print(f"Sources: {msg}", file=sys.stderr, flush=True)
            return did
    if did:
        notify_change()
    return did


def _ours(captioned):
    """The caption GP Sync wrote, or None ("-" marks an item that kept its own caption)."""
    return None if captioned in (None, "-") else captioned


def _set_sources(column, value, paths):
    for i in range(0, len(paths), 500):
        part = paths[i : i + 500]
        sq(
            f"UPDATE provenance SET {column}=? WHERE path IN ({','.join('?' * len(part))})",
            (value, *part),
        )


def sources_report(source="", limit=600):
    """Counts per source and device, and the files of one source with the evidence for it."""
    cfg = get_settings()["sources"]
    backed = backed_folders()
    indexed = {
        str(MEDIA / e[0]): e for e in state.get("index") or [] if backed is None or e[0].split("/", 1)[0] in backed
    }
    rows = [
        r
        for r in sq(
            f"""SELECT path, source, decision, {_EFFECTIVE}, app, device, app_version, os_version, taken, confidence,
                       reasons, est_date, est_lo, est_hi, est_reason, album, archived, captioned FROM provenance"""
        )
        if r[0] in indexed
    ]
    uploaded = {
        p: k
        for p, k in q("SELECT path, media_key FROM files WHERE status IN ('uploaded','exists') AND media_key != ''")
    }
    counts = collections.Counter(r[3] for r in rows)
    devices = collections.Counter(r[5] or "Unknown camera" for r in rows if r[3] == provenance.CAMERA)
    if source not in provenance.SOURCES:
        source = next((s for s in provenance.APP_SOURCES if counts.get(s)), "snapchat")
    picked = [r for r in rows if r[3] == source]
    picked.sort(key=lambda r: -(r[11] or r[8] or indexed[r[0]][5] or 0))
    items = []
    for (path, detected, decision, eff, app, device, app_ver, os_ver, taken, confidence, reasons, est, lo, hi,
         est_reason, album, archived, captioned) in picked[:limit]:  # fmt: skip
        e = indexed[path]
        key = uploaded.get(path, "")
        items.append(
            {
                "name": rel(path),
                "kind": "video" if e[1] else "photo",
                "size": e[2],
                "mtime": int(e[5]),
                "source": eff,
                "detected": detected,
                "decided": decision is not None,
                "app": app or "",
                "device": provenance.APPLE_MODELS.get(device or "", device or ""),
                "app_version": app_ver or "",
                "os_version": os_ver or "",
                "taken": taken,
                "confidence": confidence or "",
                "reasons": json.loads(reasons or "[]"),
                "estimate": {"date": est, "lo": lo, "hi": hi, "reason": est_reason or ""} if est else None,
                "uploaded": bool(key),
                "google_url": f"https://photos.google.com/photo/{urllib.parse.quote(key, safe='')}" if key else "",
                "album": album or "",
                "archived": bool(archived),
                "captioned": _ours(captioned) or "",
            }
        )
    account = _main_account("")
    refreshed = meta_get(f"library_refreshed:{account}") if account else None
    return {
        "source": source,
        "sources": list(provenance.SOURCES),
        "app_sources": list(provenance.APP_SOURCES),
        "labels": provenance.LABELS,
        "counts": {s: counts.get(s, 0) for s in provenance.SOURCES},
        "devices": [{"name": n, "files": c} for n, c in devices.most_common()],
        "checked": len(rows),
        "total": len(indexed),
        "estimated": sum(1 for r in rows if r[3] == "snapchat" and r[11]),
        "items": items,
        "more": max(0, len(picked) - limit),
        "settings": cfg,
        "account": account,
        "refreshed": float(refreshed) if refreshed else None,
        "refreshing": bool(account) and account in _refreshing,
        "needs_library": sources_state["needs_library"],
        "error": sources_state["error"],
    }


def _source_paths(names):
    return [str(MEDIA / n) for n in names if clean_folder(n)]


def sources_decide(names, source):
    """Correct the label of files: a source, or "auto" for the detected one."""
    if source != "auto" and source not in provenance.SOURCES:
        raise ValueError("unknown source")
    paths = _source_paths(names)
    if paths:
        _set_sources("decision", None if source == "auto" else source, paths)
        refresh_estimates()
        reclaim_wake.set()
    return {"updated": len(paths)}


def sources_accept_dates(names):
    """Use the estimated date for these Snapchat saves: it becomes their picked date, and ones
    already in Google wait in Fix Dates for the user to delete them there."""
    accepted = []
    for path in _source_paths(names):
        est = estimated_date(path)
        if est is None:
            continue
        if sq("UPDATE media_dates SET manual=? WHERE path=? AND inside=0 RETURNING path", (est, path)):
            accepted.append(rel(path))
    fixing = dates_fix(accepted)["queued"] if accepted else 0
    return {"accepted": len(accepted), "queued": fixing}
