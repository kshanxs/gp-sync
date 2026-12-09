"""Free up Google storage, copy between accounts, keep two accounts in sync, and the checker that confirms each step."""

import collections
import concurrent.futures
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import cache
import pace
from albums import _b64_hash, _refresh_requests, add_to_album
from alerts import alert
from config import DATA
from downloads import Lanes, _download, _keep_download, reclaim_state
from google_accounts import accounts
from google_library import (
    _library_db,
    _library_items,
    _library_rows,
    _reclaim_client,
    _refreshing,
    _reupload,
    _seconds,
    outage_kind,
    reclaim_wake,
    update_library,
)
from phone_uploads import fmt_bytes
from settings import get_settings
from store import CONN, db_lock, log, meta_get, meta_set, notify_change, q

RECLAIM_KINDS = {1: "photo", 2: "video"}


def reclaim_blocked(account):
    """True after Google counted one of our re-uploads: then nothing more is moved."""
    return bool(q("SELECT 1 FROM reclaim WHERE account=? AND state='counts' LIMIT 1", (account,)))


def storage_report(account, limit=500, kind="all"):
    """What counts against Google storage in an account, biggest first, with progress."""
    only = kind  # the kind to list; a loop below reuses the name `kind` for each row's type
    refreshed = meta_get(f"library_refreshed:{account}")
    out = {
        "account": account,
        "refreshed": float(refreshed) if refreshed else None,
        "refreshing": account in _refreshing,
        "error": reclaim_state[account]["error"],
        "blocked": reclaim_blocked(account),
        "current": next(iter(_reclaim_working(account)), None),
        "working": _reclaim_working(account),
        "paused": reclaim_paused(account),
        "check": check_info(account),
        "prefs": get_settings()["reclaim"],
        "pace": pace.get(account, "storage").report(get_settings()["reclaim"]["workers"]),
        "summary": storage_summary(),
        "free_space": shutil.disk_usage(DATA).free if DATA.exists() else 0,
    }
    rows = _library_items(account)
    jobs = {
        r[0]: r
        for r in q(
            """SELECT media_key, dedup_key, name, kind, size, quota, taken, state, error, new_key, updated
               FROM reclaim WHERE account=?""",
            (account,),
        )
    }
    ours = set(_own_uploads(account))
    items, counted, counted_bytes, total, ours_counted, ours_seen = [], 0, 0, 0, 0, 0
    kinds = {k: {"count": 0, "bytes": 0} for k in RECLAIM_TYPES}
    # Everything of yours Google holds, each file once at its full size, and how much of it is free.
    stored = {"count": 0, "bytes": 0, "free_count": 0, "free_bytes": 0,
              **{k: {"count": 0, "bytes": 0} for k in RECLAIM_TYPES}}  # fmt: skip
    for key, dedup, name, kind, size, quota, taken in rows or []:
        total += 1
        stored["count"] += 1
        stored["bytes"] += size or 0
        stored[RECLAIM_KINDS.get(kind, "photo")]["count"] += 1
        stored[RECLAIM_KINDS.get(kind, "photo")]["bytes"] += size or 0
        if not quota:
            stored["free_count"] += 1
            stored["free_bytes"] += size or 0
        if dedup in ours:
            ours_seen += 1
            ours_counted += bool(quota)
        if quota:
            counted += 1
            counted_bytes += quota
            k = kinds[RECLAIM_KINDS.get(kind, "photo")]
            k["count"] += 1
            k["bytes"] += quota
            items.append((key, dedup, name, RECLAIM_KINDS.get(kind, "photo"), size, quota, _seconds(taken)))
    listed = {i[0] for i in items}
    # Items no longer in the library list (freed, or deleted in Google): ones still under way or
    # failed always; freed ones only when the list has room for them (they come last anyway).
    gone = [j for key, j in jobs.items() if key not in listed]
    finished = ("done", "counted")
    for j in [j for j in gone if j[7] not in finished] + (
        [j for j in gone if j[7] in finished] if len(items) < limit else []
    ):
        items.append(j[:7])
    rank = {"queued": 0, "downloaded": 0, "in_google": 0, "checking": 0, "failed": 1, "counts": 1,
            "done": 3, "counted": 3}  # fmt: skip
    # Under way first (so they are always on screen), then what went wrong, then the rest, biggest first.
    items.sort(key=lambda i: (rank.get(jobs[i[0]][7], 2) if i[0] in jobs else 2, -(i[5] or 0), i[2] or ""))

    def job(key):
        j = jobs.get(key)
        return {"state": j[7], "error": j[8] or "", "new_key": j[9] or "", "updated": j[10]} if j else {"state": ""}

    # Google's Trash still counts until it is emptied (by hand, after 60 days, or by GP Sync for
    # originals it freed: see empty_freed_trash).
    trash = (_library_rows(
        account,
        """SELECT COUNT(*), COALESCE(SUM(quota_charged_bytes), 0) FROM remote_media WHERE origin = 'self'
           AND COALESCE(trash_timestamp, 0) != 0 AND quota_charged_bytes > 0""",
    ) or [(0, 0)])[0]  # fmt: skip
    done = q("SELECT COUNT(*), SUM(quota) FROM reclaim WHERE account=? AND state='done'", (account,))[0]
    sql = "SELECT COUNT(*) FROM files WHERE account=? AND status IN ('uploaded','exists')"
    backed_up = q(sql, (account,))[0][0]
    left = q(
        """SELECT COUNT(*), SUM(quota) FROM reclaim WHERE account=?
           AND state IN ('queued', 'downloaded', 'in_google', 'checking')""",
        (account,),
    )[0]
    # Speed over the last hour: storage freed between the first start and the last finish.
    recent = q(
        """SELECT SUM(quota), MIN(started), MAX(finished) FROM reclaim WHERE account=? AND state='done'
           AND started IS NOT NULL AND finished > ?""",
        (account, time.time() - 3600),
    )[0]
    span = (recent[2] - recent[1]) if recent[1] and recent[2] else 0
    rate = (recent[0] or 0) / span if span > 0 else 0
    # Only the chosen kind's items are listed, so "Videos" still fills the list even when the biggest
    # items overall are photos. The totals above stay for all kinds.
    shown_items = [i for i in items if only in ("all", i[3])][:limit]
    # Each shown item's shape, so the page can lay them out in rows at their real proportions.
    dims = {}
    for i in range(0, len(shown_items), 500):
        part = [it[0] for it in shown_items[i : i + 500]]
        for key, w, h in (
            _library_rows(
                account,
                f"SELECT media_key, width, height FROM remote_media WHERE media_key IN ({','.join('?' * len(part))})",
                part,
            )
            or []
        ):
            if w and h:
                dims[key] = (w, h)
    return {
        **out,
        "listed": rows is not None,
        "total": total,
        "counted": counted,
        "counted_bytes": counted_bytes,
        "trash": {"count": trash[0], "bytes": trash[1]},
        "stored": stored,
        "kinds": kinds,
        "ours": {
            "seen": ours_seen,
            "counted": ours_counted,
            # Files GP Sync backed up to this account (0: its folders go to other accounts).
            "uploaded": backed_up,
        },
        "freed": {"count": done[0], "bytes": done[1] or 0},
        # Still to free, and how fast it went in the last hour (bytes of storage freed per second).
        "left": {"count": left[0], "bytes": left[1] or 0, "rate": rate},
        "items": [
            {
                "key": key,
                "name": name,
                "kind": kind,
                "size": size,
                "quota": quota,
                "taken": taken,
                "google_url": f"https://photos.google.com/photo/{key}",
                "width": dims.get(key, (None, None))[0],
                "height": dims.get(key, (None, None))[1],
                **job(key),
            }
            for key, _dedup, name, kind, size, quota, taken in shown_items
        ],
    }


# Items Free storage may move: the account's own, counting against storage, not in the Trash or
# the Locked folder.
# Motion photos are left out: Google's download of one is only its still, so a re-upload would lose
# the motion.
_MOVABLE = """quota_charged_bytes > 0 AND origin = 'self' AND COALESCE(trash_timestamp, 0) = 0
              AND COALESCE(is_locked, 0) = 0 AND COALESCE(is_micro_video, 0) = 0"""
RECLAIM_TYPES = {"photo": 1, "video": 2}


def reclaim_queue_all(account, kind="all", keep=False):
    """Queue everything that counts against storage: only photos, only videos, or both."""
    if kind not in ("all", *RECLAIM_TYPES):
        raise ValueError("kind must be photo, video or all")
    where, args = _MOVABLE, ()
    if kind != "all":
        where += " AND type = ?"
        args = (RECLAIM_TYPES[kind],)
    # One media_key per item (the canonical copy): albums repeat the same photo, and freeing works
    # on the whole item anyway. SQLite returns the bare column from the row holding MAX(is_canonical).
    keys = [
        r[0]
        for r in _library_rows(
            account,
            f"SELECT media_key, MAX(is_canonical) FROM remote_media WHERE {where} GROUP BY dedup_key",
            args,
        )
        or []
    ]
    busy = {k for (k,) in q("SELECT media_key FROM reclaim WHERE account=? AND state NOT IN ('failed', 'cancelled')",
                            (account,))}  # fmt: skip
    return reclaim_queue(account, [k for k in keys if k not in busy], keep)


def reclaim_queue(account, keys, keep=False):
    """Ask for items to be downloaded (biggest first, one at a time)."""
    wanted = set(keys)
    rows = _library_rows(
        account,
        f"""SELECT media_key, dedup_key, file_name, type, size_bytes, quota_charged_bytes, utc_timestamp,
                  is_favorite, is_archived, caption FROM remote_media WHERE {_MOVABLE}""",
    )
    cost = collections.Counter()  # every copy of a file is charged, and freeing deletes them all
    for r in rows or []:
        cost[r[1]] += r[5] or 0
    n = 0
    for key, dedup, name, kind, size, quota, taken, fav, arch, cap in rows or []:
        if key not in wanted:
            continue
        quota = cost[dedup] or quota
        q(
            """INSERT INTO reclaim (account, media_key, dedup_key, name, kind, size, quota, taken, favorite,
                                    archived, caption, state, updated, keep)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,'queued',?,?)
               ON CONFLICT(account, media_key) DO UPDATE SET state='queued', error='', keep=excluded.keep
               WHERE state IN ('failed', 'cancelled')""",
            (account, key, dedup, name, RECLAIM_KINDS.get(kind, "photo"), size, quota, _seconds(taken),
             int(bool(fav)), int(bool(arch)), "" if _junk_caption(cap) else cap or "", time.time(), int(bool(keep))),
        )  # fmt: skip
        n += 1
    reclaim_wake.set()
    return {"queued": n}


# Auto free storage (Settings: reclaim.auto): what a phone's Google Photos app backs up counts
# against storage. Every AUTO_FREE_EVERY seconds each account's library list is brought up to date
# (only what changed is read) and new items that count are queued, as Free up would: downloaded,
# checked, deleted in Google and uploaded again free. An item is left AUTO_FREE_SETTLE seconds after
# it reached Google first, so the phone has finished with it. Items Free storage has handled before
# (freed, failed, cancelled) are never queued again by this.
AUTO_FREE_EVERY = 15 * 60
AUTO_FREE_SETTLE = 10 * 60
_auto_free_at = {}  # account -> when its library was last looked at for new items


def auto_free_step(account, make_client=None, now=None):
    """Queue the new items that count against storage in this account. True if it queued any."""
    now = time.time() if now is None else now
    if not get_settings()["reclaim"].get("auto") or reclaim_paused(account):
        return False
    if now - _auto_free_at.get(account, 0) < AUTO_FREE_EVERY:
        return False
    _auto_free_at[account] = now
    if reclaim_blocked(account) or _own_uploads_count(account):
        return False  # freeing wouldn't work here now: nothing new is taken on
    update_library((make_client or _reclaim_client)(account), account)
    known = {k for (k,) in q("SELECT media_key FROM reclaim WHERE account=?", (account,))}
    settled = int((now - AUTO_FREE_SETTLE) * 1000)  # Google's times are in milliseconds
    keys = [
        k
        for k, first in _library_rows(
            account,
            f"""SELECT media_key, MIN(server_creation_timestamp) FROM remote_media WHERE {_MOVABLE}
                GROUP BY dedup_key""",
        )
        or []
        if k not in known and (first or 0) <= settled
    ]
    if not keys:
        return False
    keep = get_settings()["reclaim"].get("keep", False)
    n = reclaim_queue(account, keys, keep)["queued"]
    if n:
        log(f"Auto free storage: {n} new item(s) from a phone backup queued in {account}", "info")
    return bool(n)


def reclaim_use_copy(account, keys, keep=False):
    """Free items Google only serves a changed copy of, with that copy: the user's choice. Each is
    downloaded again from Google's original link and used if complete, about the original's size and
    a photo or video that opens. Only items refused for that reason are taken."""
    n = 0
    for key in keys:
        n += len(q(
            """UPDATE reclaim SET use_copy=1, state='queued', error='', local='', local_hash='', keep=?
               WHERE account=? AND media_key=? AND state='failed' AND error LIKE '%changed copy%'
               RETURNING media_key""",
            (int(bool(keep)), account, key),
        ))  # fmt: skip
    if n:
        log(f"Freeing {n} item(s) with the copy Google serves, as chosen ({account})", "info")
        reclaim_wake.set()
        notify_change()
    return {"queued": n}


def reclaim_cancel(account, keys):
    """Forget items that are waiting (their downloaded copy is removed). Never touches Google."""
    n = 0
    for key in keys:
        rows = q(
            """SELECT local FROM reclaim WHERE account=? AND media_key=?
               AND state IN ('queued', 'downloaded', 'in_google', 'failed')""",
            (account, key),
        )
        if not rows:
            continue
        if rows[0][0]:
            shutil.rmtree(Path(rows[0][0]).parent, ignore_errors=True)
        q("DELETE FROM reclaim WHERE account=? AND media_key=?", (account, key))
        n += 1
    return {"cancelled": n}


def _set_reclaim(account, key, state_, error="", **cols):
    sets = ", ".join(f"{c}=?" for c in cols)
    q(
        f"UPDATE reclaim SET state=?, error=?, updated=?{', ' + sets if sets else ''} WHERE account=? AND media_key=?",
        (state_, error, time.time(), *cols.values(), account, key),
    )
    notify_change()


def reclaim_paused(account):
    """The user paused Free storage for this account: items under way finish their step, nothing new starts."""
    return meta_get(f"reclaim_paused:{account}") == "1"


_reclaim_jobs_lock = threading.Lock()


def _reclaim_working(account):
    """Progress of every item being worked on in an account, in the order they started."""
    with _reclaim_jobs_lock:
        return [dict(t["current"]) for t in reclaim_state[account]["jobs"].values() if t.get("current")]


def reclaim_summary():
    """Free storage in every account, for the status: what waits, what runs, what was freed."""
    out = {}
    for acc, st_, n, b in q("SELECT account, state, COUNT(*), SUM(quota) FROM reclaim GROUP BY account, state"):
        a = out.setdefault(acc, {"queued": 0, "working": 0, "done": 0, "freed": 0, "failed": 0, "paused": False})
        if st_ in ("queued", "downloaded", "in_google", "checking"):
            a["queued"] += n
        elif st_ == "done":
            a["done"], a["freed"] = n, b or 0
        elif st_ in ("failed", "counts"):
            a["failed"] += n
    for acc, a in out.items():
        a["working"] = len(_reclaim_working(acc))
        a["paused"] = reclaim_paused(acc)
    return out


_counted_cache = {}  # account -> (library file times, bytes counted against storage)


def counted_bytes(account):
    """Bytes that count against Google storage in an account, as Google One shows them: every copy
    of a file, and what waits in Google's Trash (charged until it is emptied), from its library list
    here. None when the library hasn't been read. Worked out again only when the library changes."""
    path = _library_db(account)
    try:
        files = tuple(
            (st.st_mtime_ns, st.st_size) for f in (path, Path(f"{path}-wal")) if f.exists() for st in [os.stat(f)]
        )
    except OSError:
        files = ()
    if not files:
        return None
    stamp = (files, meta_get(f"library_refreshed:{account}"))  # every library read sets the second
    cached = _counted_cache.get(account)
    if cached and cached[0] == stamp:
        return cached[1]
    rows = _library_rows(
        account,
        "SELECT COALESCE(SUM(quota_charged_bytes), 0) FROM remote_media WHERE origin = 'self'",
    )
    value = None if rows is None else int(rows[0][0] or 0)
    _counted_cache[account] = (stamp, value)
    return value


def storage_summary():
    """Free storage for every connected account, for the account list: what still counts against
    storage, and how freeing is going."""
    out = reclaim_summary()
    blank = {"queued": 0, "working": 0, "done": 0, "freed": 0, "failed": 0, "paused": False}
    for acc, _ in accounts():
        out.setdefault(acc, {**blank, "paused": reclaim_paused(acc)})["counted"] = counted_bytes(acc)
    return out


def _junk_caption(cap):
    """gpmc lists an item without a caption as "{}" (an empty field): that is not a caption."""
    return isinstance(cap, str) and cap.startswith("{") and cap.endswith("}")


OURS_COUNT = "GP Sync's own uploads count against storage in this account: nothing deleted"


def _own_uploads(account):
    """Checksums (as Google's dedup keys) of the files GP Sync itself uploaded to this account. Files
    it found already in Google (status 'exists': the phone backed them up, often counting against
    storage) are not its uploads and say nothing about whether its uploads are free."""
    return [
        _b64_hash(bytes.fromhex(h))
        for (h,) in q("SELECT sha1 FROM files WHERE sha1 != '' AND status = 'uploaded' AND account=?", (account,))
    ]


def _own_uploads_count(account):
    """True when GP Sync's own uploads count against storage in this account: freeing would only
    move the cost, so nothing is deleted there. When they don't (any more), the note left on items
    that waited for it is cleared, so they don't keep saying so while they wait their turn."""
    ours = _own_uploads(account)
    for i in range(0, len(ours), 500):
        part = ours[i : i + 500]
        rows = _library_rows(
            account,
            f"""SELECT 1 FROM remote_media WHERE quota_charged_bytes > 0 AND COALESCE(trash_timestamp, 0) = 0
                AND dedup_key IN ({",".join("?" * len(part))}) LIMIT 1""",
            part,
        )
        if rows:
            return True
    q(
        "UPDATE reclaim SET error='' WHERE account=? AND error=? AND state IN ('queued', 'downloaded', 'in_google')",
        (account, OURS_COUNT),
    )
    if reclaim_state[account]["error"] == OURS_COUNT:
        reclaim_state[account]["error"] = ""
    return False


def _restore_details(client, dedup, favorite, archived, caption):
    """Favourite, archived and caption come back (they belong to the file, not to an album)."""
    for step in (
        lambda: favorite and client.api.set_favorite(dedup, True),
        lambda: archived and client.api.set_archived([dedup], True),
        lambda: (
            caption and not _junk_caption(caption) and client.api.set_item_caption(dedup_key=dedup, caption=caption)
        ),
    ):
        try:
            step()
        except Exception as e:
            print(f"Free storage: couldn't restore details: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


COPY_DIR = DATA / "copy"
# Progress and the last error per (source, destination): each pair copies on its own worker.
copy_state = collections.defaultdict(lambda: {"current": None, "error": "", "jobs": {}})
copy_wake = threading.Event()
_OWNED = "origin = 'self' AND COALESCE(trash_timestamp, 0) = 0 AND COALESCE(is_locked, 0) = 0 AND is_canonical"
# What Copy accounts may copy: not motion photos (Google's download of one is only its still).
_COPYABLE = _OWNED + " AND COALESCE(is_micro_video, 0) = 0"


def _year(ts):
    return time.gmtime(ts).tm_year if ts else None


def copy_report(src, dst):
    """What account `src` has that `dst` doesn't, and how copying is going."""
    src_rows = _library_rows(
        src,
        f"""SELECT dedup_key, type, size_bytes, utc_timestamp, media_key, file_name FROM remote_media
            WHERE {_COPYABLE} ORDER BY utc_timestamp DESC""",
    )
    dst_keys = _library_rows(dst, "SELECT dedup_key FROM remote_media")
    have = {k for (k,) in dst_keys or []}
    jobs = dict(q("SELECT state, COUNT(*) FROM copyjobs WHERE src=? AND dst=? GROUP BY state", (src, dst)))
    handled = {k for (k,) in q("SELECT dedup_key FROM copyjobs WHERE src=? AND dst=?", (src, dst))}
    todo = {"photo": [0, 0], "video": [0, 0]}
    years = {}
    in_dst = 0
    dups = {}  # media key -> item: already in dst, or the same file twice in src. Never copied.
    seen = set()
    for dedup, kind, size, taken, key, name in src_rows or []:
        twice = dedup in seen
        seen.add(dedup)
        if dedup in handled and not twice:
            continue  # on the copy list (or copied: then the other account has it because of us)
        if dedup in have or twice:
            in_dst += not twice
            dups[key] = (key, name, RECLAIM_KINDS.get(kind, "photo"), size, _seconds(taken),
                         "Already in " + dst if not twice else "The same file twice in " + src)  # fmt: skip
            continue
        k = RECLAIM_KINDS.get(kind, "photo")
        todo[k][0] += 1
        todo[k][1] += size or 0
        y = _year(_seconds(taken))
        if y:
            years[y] = years.get(y, 0) + 1

    def refreshed(acc):
        v = meta_get(f"library_refreshed:{acc}")
        return float(v) if v else None

    done = q(
        "SELECT COUNT(*), SUM(size) FROM copyjobs WHERE src=? AND dst=? AND state IN ('copied', 'done')", (src, dst)
    )[0]
    queued = q("SELECT COUNT(*), SUM(size) FROM copyjobs WHERE src=? AND dst=? AND state='queued'", (src, dst))[0]
    # Copies timed from 1.5.4 on: how long they took, for the speed shown on the page.
    timed = q(
        """SELECT COUNT(*), SUM(finished - started), SUM(size) FROM copyjobs WHERE src=? AND dst=?
           AND state IN ('copied', 'done') AND started IS NOT NULL AND finished >= started""",
        (src, dst),
    )[0]
    recent = q(
        """SELECT media_key, name, kind, size, taken, state, error, updated FROM copyjobs
           WHERE src=? AND dst=? AND state != 'queued' ORDER BY updated DESC LIMIT 40""",
        (src, dst),
    )
    failed = q(
        """SELECT media_key, name, kind, size, taken, state, error, updated FROM copyjobs
           WHERE src=? AND dst=? AND state IN ('failed', 'counts') ORDER BY updated DESC LIMIT 100""",
        (src, dst),
    )
    for key, name, kind, size, taken in q(
        "SELECT media_key, name, kind, size, taken FROM copyjobs WHERE src=? AND dst=? AND state='exists'", (src, dst)
    ):  # Google said the other account had it when uploading
        dups.setdefault(key, (key, name, kind, size, taken, "Already in " + dst))
    dup_list = sorted(dups.values(), key=lambda d: -(d[4] or 0))

    def item(r):
        key, name, kind, size, taken, state_, error, updated = r
        return {"key": key, "name": name, "kind": kind, "size": size, "taken": taken, "state": state_,
                "error": error or "", "updated": updated}  # fmt: skip

    return {
        "src": src,
        "dst": dst,
        "listed": {"src": src_rows is not None, "dst": dst_keys is not None},
        "refreshed": {"src": refreshed(src), "dst": refreshed(dst)},
        "refreshing": bool(_refreshing & {src, dst}) or any(a in (src, dst) for a in _refresh_requests),
        "error": copy_state[(src, dst)]["error"] or reclaim_state[src]["error"] or reclaim_state[dst]["error"],
        "paused": meta_get("copy_paused") == "1",
        "current": next(iter(_copy_working(src, dst)), None),
        "working": _copy_working(src, dst),
        "src_total": len(src_rows or []),
        "in_dst": in_dst,
        "duplicates": {
            "count": len(dup_list),
            "bytes": sum(d[3] or 0 for d in dup_list),
            "items": [
                {
                    "key": k,
                    "name": n,
                    "kind": kd,
                    "size": sz,
                    "taken": t,
                    "state": "exists",
                    "error": why,
                    "updated": 0,
                }
                for k, n, kd, sz, t, why in dup_list[:60]
            ],
        },
        "todo": {k: {"count": c, "bytes": b} for k, (c, b) in todo.items()},
        "years": dict(sorted(years.items())),
        "jobs": {
            "queued": jobs.get("queued", 0),
            "queued_bytes": queued[1] or 0,
            "copied": jobs.get("copied", 0) + jobs.get("done", 0),
            "copied_bytes": done[1] or 0,
            "verified": jobs.get("done", 0),
            "exists": jobs.get("exists", 0),
            "failed": jobs.get("failed", 0),
            "counts": jobs.get("counts", 0),
            "timed": timed[0] or 0,
            "seconds": timed[1] or 0,
            "timed_bytes": timed[2] or 0,
        },
        "recent": [item(r) for r in recent],
        "failed": [item(r) for r in failed],
        "free_space": shutil.disk_usage(DATA).free if DATA.exists() else 0,
        "check": check_info(dst),
        "mirror": mirror_info(src, dst),
    }


def copy_candidates(src, dst, kinds=("photo", "video"), from_year=None, to_year=None, query="", offset=0, limit=60):
    """Browse distinct, eligible source items without putting them on the copy queue."""
    rows = _library_rows(
        src,
        f"""SELECT media_key, dedup_key, file_name, type, size_bytes, utc_timestamp
            FROM remote_media WHERE {_COPYABLE} ORDER BY utc_timestamp DESC, media_key""",
    )
    target = _library_rows(dst, "SELECT dedup_key FROM remote_media")
    if rows is None or target is None:
        raise ValueError("Read both libraries before copying")
    have = {k for (k,) in target}
    handled = {k for (k,) in q("SELECT dedup_key FROM copyjobs WHERE src=? AND dst=?", (src, dst))}
    selected = []
    for key, dedup, name, kind, size, taken in rows:
        k = RECLAIM_KINDS.get(kind, "photo")
        t = _seconds(taken)
        y = _year(t)
        if dedup in have or dedup in handled or k not in kinds:
            continue
        if (from_year and (not y or y < from_year)) or (to_year and (not y or y > to_year)):
            continue
        if query and query.casefold() not in (name or "").casefold():
            continue
        handled.add(dedup)
        selected.append({"key": key, "name": name or "", "kind": k, "size": size or 0, "taken": t})
    return {
        "total": len(selected),
        "bytes": sum(i["size"] for i in selected),
        "items": selected[offset : offset + limit],
    }


def copy_summary():
    """Copy accounts across every pair, for the status: items waiting, copies Google hasn't
    confirmed yet, and whether copying is paused."""
    counts = dict(q("SELECT state, COUNT(*) FROM copyjobs GROUP BY state"))
    return {"queued": counts.get("queued", 0), "checking": counts.get("copied", 0),
            "done": counts.get("done", 0) + counts.get("exists", 0),
            "paused": meta_get("copy_paused") == "1"}  # fmt: skip


def copy_start(src, dst, kinds=("photo", "video"), from_year=None, to_year=None, keys=None, skip=()):
    """Queue everything `src` owns that `dst` doesn't have yet (with the chosen filters). `skip`:
    source media keys never to queue (copies GP Sync made into `src` from `dst`)."""
    if meta_get("copy_paused") == "1" and q("SELECT 1 FROM copyjobs WHERE state='counts' LIMIT 1"):
        raise ValueError("Copying is paused because Google counted a copy against storage; review and resume first")
    src_rows = _library_rows(
        src,
        f"""SELECT media_key, dedup_key, file_name, type, size_bytes, utc_timestamp, is_favorite, is_archived,
                   caption FROM remote_media WHERE {_COPYABLE} ORDER BY utc_timestamp DESC, media_key""",
    )
    if src_rows is None:
        raise ValueError("Read the library of the account to copy from first")
    dst_rows = _library_rows(dst, "SELECT dedup_key FROM remote_media")
    if dst_rows is None:
        raise ValueError("Read the library of the account to copy to first")
    have = {k for (k,) in dst_rows}
    handled = {k for (k,) in q("SELECT dedup_key FROM copyjobs WHERE src=? AND dst=?", (src, dst))}
    if keys is not None:
        if not isinstance(keys, list) or len(keys) > 5000 or any(not isinstance(k, str) for k in keys):
            raise ValueError("Select at most 5,000 valid items at a time")
        keys = set(keys)
    now = time.time()
    batch = []
    for key, dedup, name, kind, size, taken, fav, arch, cap in src_rows:
        k = RECLAIM_KINDS.get(kind, "photo")
        t = _seconds(taken)
        y = _year(t)
        if dedup in have or dedup in handled or k not in kinds or (keys is not None and key not in keys):
            continue  # duplicates (already there) are never copied
        if key in skip:
            continue
        if (from_year and (not y or y < from_year)) or (to_year and (not y or y > to_year)):
            continue
        handled.add(dedup)  # the same file twice: copy it once
        batch.append((src, dst, key, dedup, name, k, size, t, int(bool(fav)), int(bool(arch)), cap or "", now))
    with db_lock:
        before = CONN.total_changes
        CONN.executemany(
            """INSERT OR IGNORE INTO copyjobs (src, dst, media_key, dedup_key, name, kind, size, taken, favorite,
                                              archived, caption, state, updated)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,'queued',?)""",
            batch,
        )
        queued = CONN.total_changes - before
        CONN.commit()
    cache.bump()
    copy_wake.set()
    if queued:
        log(f"Copying {queued} items from {src} to {dst}", "account")
    return {"queued": queued}


MIRROR_EVERY = 3600  # seconds between comparing the libraries of a pair kept in sync


def mirror_get(src, dst):
    """Keep in sync for a pair: "off", "one" (src → dst) or "both"."""
    on = {(a, b) for a, b in q("SELECT src, dst FROM mirrors WHERE (src=? AND dst=?) OR (src=? AND dst=?)",
                                (src, dst, dst, src))}  # fmt: skip
    return "both" if len(on) == 2 else "one" if (src, dst) in on else "reverse" if on else "off"


def mirror_set(src, dst, mode):
    """Turn Keep in sync on (one way or both ways) or off for two accounts. Turning it on compares the
    libraries straight away."""
    if mode not in ("off", "one", "both"):
        raise ValueError("Choose off, one way or both ways")
    q("DELETE FROM mirrors WHERE (src=? AND dst=?) OR (src=? AND dst=?)", (src, dst, dst, src))
    pairs = [] if mode == "off" else [(src, dst)] if mode == "one" else [(src, dst), (dst, src)]
    now = time.time()
    for a, b in pairs:
        q("INSERT INTO mirrors (src, dst, added, last_run) VALUES (?, ?, ?, NULL)", (a, b, now))
    arrow = {"off": "stopped", "one": f"{src} → {dst}", "both": f"{src} ↔ {dst}"}[mode]
    log(f"Keep in sync: {arrow}", "account")
    mirror_wake.set()
    return {"mode": mirror_get(src, dst)}


def mirror_info(src, dst):
    """Keep in sync for the Copy accounts page: the mode, and when the libraries are compared."""
    rows = q("SELECT src, dst, last_run, last_queued, error FROM mirrors WHERE (src=? AND dst=?) OR (src=? AND dst=?)",
             (src, dst, dst, src))  # fmt: skip
    last = max((r[2] or 0 for r in rows), default=0) or None
    return {
        "mode": mirror_get(src, dst),
        "last_run": last,
        "next_run": (min((r[2] or 0) for r in rows) + MIRROR_EVERY) if rows else None,
        "queued": sum(r[3] or 0 for r in rows if r[2] == last) if last else 0,
        "error": next((r[4] for r in rows if r[4]), ""),
    }


def mirror_run(src, dst, make_client=None):
    """Compare both libraries and queue what `src` has and `dst` lacks. Items already in both are
    skipped by checksum, and so are copies GP Sync made into `src` from `dst` (no copying back).
    The copies then go through the usual copy queue: the file on this server first, 4 at a time,
    confirmed by the checker. Returns how many items were queued."""
    make_client = make_client or _reclaim_client
    connected = dict(accounts())
    try:
        if src not in connected or dst not in connected:
            raise RuntimeError(f"{src if src not in connected else dst} is no longer connected")
        for acc in (src, dst):
            update_library(make_client(acc), acc)
        came_back = {k for (k,) in q("SELECT new_key FROM copyjobs WHERE src=? AND dst=? AND new_key IS NOT NULL",
                                     (dst, src))}  # fmt: skip
        queued = copy_start(src, dst, skip=came_back)["queued"]
        q("UPDATE mirrors SET last_run=?, last_queued=?, error='' WHERE src=? AND dst=?",
          (time.time(), queued, src, dst))  # fmt: skip
        return queued
    except Exception as e:
        msg = outage_kind(e) or f"{type(e).__name__}: {e}"[:300]
        print(f"Keep in sync {src} → {dst}: {msg}", file=sys.stderr, flush=True)
        # Tried again in a quarter of the usual wait.
        q("UPDATE mirrors SET last_run=?, error=? WHERE src=? AND dst=?",
          (time.time() - MIRROR_EVERY * 3 / 4, msg, src, dst))  # fmt: skip
        return 0
    finally:
        notify_change()


def mirror_step(make_client=None, now=None):
    """Compare the pairs that are due (every MIRROR_EVERY, or straight away once turned on). Nothing
    is compared while copying is paused. Returns True if a pair was compared."""
    now = time.time() if now is None else now
    if meta_get("copy_paused") == "1":
        return False
    due = q("SELECT src, dst FROM mirrors WHERE last_run IS NULL OR last_run <= ?", (now - MIRROR_EVERY,))
    for src, dst in due:
        mirror_run(src, dst, make_client)
    if due:
        copy_wake.set()
    return bool(due)


mirror_wake = threading.Event()


def mirror_worker():
    while True:
        mirror_wake.clear()
        try:
            mirror_step()
        except Exception as e:
            print(f"Keep in sync: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        mirror_wake.wait(60)


def copy_stop(src, dst):
    """Take the items that haven't started off the list (copies already made stay)."""
    n = q("DELETE FROM copyjobs WHERE src=? AND dst=? AND state='queued' RETURNING 1", (src, dst))
    return {"removed": len(n)}


def copy_retry(src, dst):
    n = q(
        "UPDATE copyjobs SET state='queued', error='' WHERE src=? AND dst=? AND state='failed' RETURNING 1", (src, dst)
    )
    copy_wake.set()
    return {"queued": len(n)}


def _set_copy(src, dst, key, state_, error="", **cols):
    sets = "".join(f", {c}=?" for c in cols)
    q(
        f"UPDATE copyjobs SET state=?, error=?, updated=?{sets} WHERE src=? AND dst=? AND media_key=?",
        (state_, error, time.time(), *cols.values(), src, dst, key),
    )
    notify_change()


def copy_step(make_client=None, pair=None):
    """Copy the next items (of one (source, destination) pair, or any): up to Settings'
    reclaim.workers at once, the same "Items at once" as Free storage. The checker (check_step)
    confirms the copies are free, apart from this. Returns True if there was something to do."""
    make_client = make_client or _reclaim_client
    if meta_get("copy_paused") == "1":
        return False
    src_, dst_ = pair or (None, None)
    rows = q(
        """SELECT src, dst, media_key, dedup_key, name, size, taken, favorite, archived, caption FROM copyjobs
           WHERE state='queued' AND (? IS NULL OR (src=? AND dst=?)) ORDER BY taken DESC LIMIT ?""",
        (src_, src_, dst_, pace.MAX),
    )
    if not rows:
        return False
    # As many as the destination's pace allows (Settings: items at once, the same as Free storage).
    rows = rows[
        : max(1, pace.get(rows[0][1], "copy").slots([r[5] for r in rows], get_settings()["reclaim"]["workers"]))
    ]
    connected = dict(accounts())
    for src, dst, *_ in rows:
        if src not in connected or dst not in connected:  # an account was removed: wait, don't fail it all
            copy_state[(src, dst)]["error"] = (
                f"{src if src not in connected else dst} is no longer connected. Copying is paused."
            )
            meta_set("copy_paused", "1")
            return False
    if len(rows) == 1:
        results = [_copy_one(rows[0], make_client)]
    else:  # several at once, each on its own thread
        with concurrent.futures.ThreadPoolExecutor(len(rows), thread_name_prefix="account copy") as pool:
            results = list(pool.map(lambda r: _copy_one(r, make_client), rows))
    check_lanes.wake(dict.fromkeys(r[1] for r in rows))  # the checker confirms the copies are free
    return any(results)


def _copy_working(src, dst):
    """Progress of every item being copied between two accounts."""
    return [dict(t["current"]) for t in list(copy_state[(src, dst)]["jobs"].values()) if t.get("current")]


def _copy_one(row, make_client):
    """Copy one item: download it from the source, check it, upload it to the destination.
    Returns False when Google or the internet is down (it stays queued)."""
    src, dst, key, dedup, name, size, taken, fav, arch, cap = row
    state_ = copy_state[(src, dst)]
    gate, fixed = pace.get(dst, "copy"), get_settings()["reclaim"]["workers"]
    how = "error"
    gate.started(size)
    track = state_["jobs"][key] = {"current": None}
    folder = COPY_DIR / f"{dst}-{key}"  # the same item can be copied to two accounts at once
    started = time.time()
    try:
        source, target = make_client(src), make_client(dst)
        track["current"] = {"key": key, "step": "downloading", "done": 0, "total": size, "name": name}
        path, have = _download(source, src, key, dedup, name, size, taken, folder=folder, track=track)
        new_key = _reupload(target, path, have, size, key, track, when=taken)
        if new_key is None:
            _set_copy(src, dst, key, "exists")
            log(f"Already in {dst}: {name}", "exists")
        else:
            _restore_details(target, have, fav, arch, cap)
            _set_copy(src, dst, key, "copied", new_key=new_key, started=started, finished=time.time())
            log(f"Copied {name} from {src} to {dst} ({fmt_bytes(size)})", "copied")
        state_["error"] = ""
        how = "ok"
        return True
    except Exception as e:
        how = pace.outcome(e)
        msg = f"{type(e).__name__}: {e}"[:300]
        print(f"Account copy: {name}: {msg}", file=sys.stderr, flush=True)
        if outage := outage_kind(e):  # Google or the internet is down: keep it queued, try again later
            state_["error"] = outage
            return False
        _set_copy(src, dst, key, "failed", msg)
        return True
    finally:
        gate.finished(size, how, fixed)
        track["current"] = None
        state_["jobs"].pop(key, None)
        shutil.rmtree(folder, ignore_errors=True)


copy_lanes = Lanes("Account copy", lambda pair: copy_step(pair=pair))


def copy_worker():
    """A lane per (source, destination) pair with work: copies to different accounts run side by side."""
    while True:
        copy_wake.clear()
        try:
            pairs = q("SELECT DISTINCT src, dst FROM copyjobs WHERE state IN ('queued', 'copied')")
            copy_lanes.wake([(s_, d) for s_, d in pairs])
        except Exception as e:
            print(f"Account copy: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        copy_wake.wait(30)


CHECK_EVERY = 60  # seconds between library reads while items wait to be confirmed
CHECK_MAX_WAIT = 15 * 60  # longest wait after Google didn't answer (it doubles from CHECK_EVERY)
CHECK_SETTLE = 30  # Google needs a moment after an upload before it lists the item
check_state = collections.defaultdict(lambda: {"next": 0.0, "wait": CHECK_EVERY, "error": "", "last": None})


def _waiting_checks(account):
    """Free uploads and copies into this account that Google hasn't confirmed yet."""
    freed = q(
        """SELECT media_key, name, size, taken, local, new_key, checks, keep, quota, uploaded_at FROM reclaim
           WHERE state='checking' AND account=?""",
        (account,),
    )
    copies = q(
        "SELECT src, media_key, new_key, name, checks, finished FROM copyjobs WHERE dst=? AND state='copied'",
        (account,),
    )
    return freed, copies


def check_info(account):
    """How checking with Google is going in one account, for the pages."""
    freed, copies = _waiting_checks(account)
    st = check_state[account]
    return {"waiting": len(freed) + len(copies), "last": st["last"], "next": st["next"] or None,
            "error": st["error"]}  # fmt: skip


def check_step(account, make_client=None, now=None, force=False):
    """Confirm, in one library read, that this account's recent free uploads and copies don't count
    against storage. At most once a minute; after a failed read the wait doubles (up to 15 minutes).
    `force`: read now, and check items uploaded a moment ago too (tests). Returns True if it read."""
    now = time.time() if now is None else now
    freed, copies = _waiting_checks(account)
    if not freed and not copies:
        check_state[account].update(error="", wait=CHECK_EVERY)
        return False
    st = check_state[account]
    settled = now - (0 if force else CHECK_SETTLE)
    if not force and (now < st["next"] or all((r[-1] or 0) > settled for r in [*freed, *copies])):
        return False
    try:
        client = (make_client or _reclaim_client)(account)
        update_library(client, account)
    except Exception as e:
        st["wait"] = min(st["wait"] * 2, CHECK_MAX_WAIT)
        st["next"] = now + st["wait"]
        st["error"] = f"{type(e).__name__}: {e}"[:300]
        print(f"Checker: couldn't read {account}'s library: {st['error']}", file=sys.stderr, flush=True)
        return False
    st.update(next=now + CHECK_EVERY, wait=CHECK_EVERY, error="", last=now)

    def charged(new_key):
        rows = _library_rows(account, "SELECT quota_charged_bytes FROM remote_media WHERE media_key=?", (new_key,))
        return None if not rows else rows[0][0]

    done = []
    for key, name, size, taken, local, new_key, checks, keep, quota, uploaded in freed:
        if (uploaded or 0) > settled:
            continue
        quota_ = charged(new_key)
        if quota_ is None:
            if (checks or 0) >= 10:
                _set_reclaim(account, key, "failed", "Uploaded, but Google hasn't listed it yet. Check later")
            else:
                _set_reclaim(account, key, "checking", checks=(checks or 0) + 1)
            continue
        if quota_:
            _set_reclaim(account, key, "counts", "Google counted this upload too, so nothing was freed")
            log(f"Free upload didn't work for {account}: stopped freeing storage", "error")
            alert("Freeing storage stopped", f"Google counted the new upload of {name} against storage.")
            continue
        if keep:  # the user wants the copy: it goes to Downloads
            _keep_download(account, Path(local), new_key, size, taken)
        shutil.rmtree(Path(local).parent, ignore_errors=True)
        _set_reclaim(account, key, "done", local="", finished=time.time())
        log(f"Freed {fmt_bytes(quota or size)} of Google storage: re-uploaded {name} for free ({account})", "freed")
        done.append(new_key)
    album = get_settings()["reclaim"]
    if done and album["album"]:
        add_to_album(client, account, album["album_name"], done)
    for src, key, new_key, name, checks, finished in copies:
        if (finished or 0) > settled:
            continue
        quota_ = charged(new_key)
        if quota_:
            _set_copy(src, account, key, "counts", "Google counted this copy against storage")
            meta_set("copy_paused", "1")
            log(f"Copy to {account} paused: Google counted {name} against storage", "error")
            alert("Account copy paused", f"Google counted the copy of {name} against the storage of {account}.")
        elif quota_ is not None:
            _set_copy(src, account, key, "done")
        elif (checks or 0) >= 10:
            _set_copy(src, account, key, "done", "Copied, but Google hasn't listed it yet")
        else:
            q("UPDATE copyjobs SET checks=COALESCE(checks, 0)+1 WHERE src=? AND dst=? AND media_key=?",
              (src, account, key))  # fmt: skip
    notify_change()
    return True


check_lanes = Lanes("Google check", check_step)


def check_worker():
    """Keeps a checker lane going for every account with items waiting to be confirmed."""
    while True:
        try:
            accs = q(
                """SELECT account FROM reclaim WHERE state='checking'
                   UNION SELECT dst FROM copyjobs WHERE state='copied'"""
            )
            check_lanes.wake([a for (a,) in accs])
        except Exception as e:
            print(f"Checker: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        time.sleep(30)
