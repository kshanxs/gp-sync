"""Deleted in Google Photos: notice what the owner deleted there, never send it again, offer to delete it here."""

import bisect
import collections
import contextlib
import os
import threading
import time
from pathlib import Path

import config
from albums import _b64_hash, _refresh_requests
from config import MEDIA, VIDEO_EXTS, ext, rel
from google_accounts import accounts
from google_library import (
    _library_db,
    _library_rows,
    _main_account,
    _reclaim_client,
    _refreshing,
    _seconds,
    reclaim_wake,
)
from phone_uploads import upload_folder_name
from settings import clean_folder
from store import log, meta_get, meta_set, notify_change, q, qmany, sq, state

GONE_LIMIT = 2000  # items listed at most
GONE_REFRESH = 6 * 3600  # each account's library list is read again this often (cheap: only changes)
GONE_LOG_EACH = 10  # more newly deleted files than this in one account are logged as one line
GONE_MARK_SECONDS = 60  # an item trashed this long before one of GP Sync's "deleted" log lines is GP Sync's
_gone_lock = threading.Lock()


def _gone_library(account):
    """(visible {media key: dedup key}, visible dedup keys, {key or dedup: trash time}) of an account's
    library list, or None when there is no list here yet. The Locked folder counts as visible: moved
    there, not deleted."""
    rows = _library_rows(account, "SELECT media_key, dedup_key, COALESCE(trash_timestamp, 0) FROM remote_media")
    if rows is None:
        return None
    keys, dedups, trashed = {}, set(), {}
    for key, dedup, trash in rows:
        if trash:
            trashed[key] = trashed[dedup] = _seconds(trash)
        else:
            keys[key] = dedup
            dedups.add(dedup)
    return keys, dedups, trashed


def _gone_ours(accs, trashed):
    """{account: keys and dedup keys GP Sync removed in Google itself}. Recorded since this version
    (gone_removed); before it, the old halves of Live Photos and deleted Snapchat copies are known,
    and items the Live Photo fix trashed are recognised by their trash time: just before its log line."""
    ours = {a: set() for a in accs}
    for a, k in q("SELECT account, key FROM gone_removed"):
        ours.setdefault(a, set()).add(k)
    for a, *ks in q("SELECT account, old_still, old_mov, prev_motion FROM live_fix"):
        ours.setdefault(a, set()).update(k for k in ks if k)
    snap = {k for row in q("SELECT media_key, dedup FROM snap_copies WHERE state='deleted'") for k in row if k}
    for a in accs:
        ours[a] |= snap
        # The Live Photo fix logs right after it trashes; Free storage, date fixes and Snapchat log
        # "Deleted … in Google Photos (account) …" after trashing and emptying (a failed emptying
        # leaves the item in the Trash). An item trashed just before such a line is GP Sync's.
        marks = sorted(
            t
            for (t,) in sq(
                "SELECT time FROM events WHERE text LIKE ? OR (kind='deleted' AND text LIKE ?)",
                (f"Live Photo % Google's Trash ({a})", f"Deleted % in Google Photos ({a})%"),
            )
            or []
        )
        if not marks:
            continue
        for key, when in trashed.get(a, {}).items():
            i = bisect.bisect_left(marks, when - 1)
            if i < len(marks) and marks[i] <= when + GONE_MARK_SECONDS:
                ours[a].add(key)
    return ours


def _gone_target(path):
    """Where the file can be deleted: its own path when its folder is writable, or the same file in
    the upload folder (on Umbrel the photo folders are read-only, the upload folder isn't). None if
    neither can be written."""
    p = Path(path)
    if os.access(p.parent, os.W_OK):
        return p
    shown = upload_folder_name()
    name = rel(p)
    if shown and name.startswith(shown + "/"):
        other = config.UPLOAD_DIR / name.removeprefix(shown + "/")
        with contextlib.suppress(OSError):
            if other.is_file() and os.path.samefile(other, p) and os.access(other.parent, os.W_OK):
                return other
    return None


def _gone_scan():
    """Every file sent to Google with where it stands in each account it went to:
    {path: [(account, state, trash time, dedup keys to delete it by)]}; state is "present",
    "trash", "deleted", "ours" (GP Sync removed or replaced it) or "unknown" (not read since, or being
    replaced). "deleted" here only means gone; gone_check counts it as the user's only when the item
    was seen in Google's Trash first: Google Photos never deletes for good without the Trash."""
    libs, refreshed = {}, {}
    for a, _ in accounts():
        lib = _gone_library(a)
        if lib is not None:
            libs[a] = lib
            refreshed[a] = float(meta_get(f"library_refreshed:{a}") or 0)
    if not libs:
        return {}
    ours = _gone_ours(list(libs), {a: lib[2] for a, lib in libs.items()})
    main = _main_account("")
    sent = collections.defaultdict(list)  # path -> [(account, key, updated)]
    sha = {}
    for p, a, key, sha1, up in q(
        "SELECT path, account, media_key, sha1, updated FROM files WHERE status IN ('uploaded','exists')"
    ):
        sent[p].append((a or main, key or "", up or 0))
        sha[p] = sha1
    for p, a, key, up in q(
        "SELECT path, account, media_key, updated FROM copies WHERE status IN ('uploaded','exists')"
    ):
        sent[p].append((a, key or "", up or 0))
    busy_dates = {p for (p,) in sq("SELECT path FROM media_dates WHERE fix IN ('waiting','in_google')")}
    busy_reclaim = {d for (d,) in q("SELECT dedup_key FROM reclaim WHERE state NOT IN ('done','failed')")}
    live = {}
    for still, mov, a, st_, key, dedup in q("SELECT still, mov, account, state, new_key, new_dedup FROM live_fix"):
        for p in (still, mov):
            if p:
                live.setdefault(p, {})[a] = (st_, key or "", dedup or "")
    # Free storage replaced an item with a free copy (other bytes, a new key): look for the copy too.
    freed = {}
    for mk, dk, nk in q(
        "SELECT media_key, dedup_key, new_key FROM reclaim WHERE state='done' AND COALESCE(new_key,'')!=''"
    ):
        freed[mk] = nk
        if dk:
            freed[dk] = nk
    # Live Photos GP Sync joined into one motion photo: other files with the same Apple content ID
    # (a second copy of the photo or its video) are its duplicates; removing them is GP Sync's work.
    joined_cids = {c for (c,) in q(
        """SELECT DISTINCT i.cid FROM live_ids i JOIN live_fix f ON i.path IN (f.still, f.mov)
           WHERE f.state IN ('done','uploaded','redate') AND COALESCE(i.cid,'')!=''"""
    )}  # fmt: skip
    cid_of = {p: c for p, c in q("SELECT path, cid FROM live_ids WHERE COALESCE(cid,'')!=''") if c in joined_cids}
    snap = collections.defaultdict(set)  # memory -> every key Google has or had for it, but deleted copies
    for p, *ks in q("SELECT path, new_key, google_key, google_dedup FROM snap_items WHERE state='done'"):
        snap[p].update(k for k in ks if k)
    for p, k, d in q("SELECT path, media_key, dedup FROM snap_copies WHERE COALESCE(state, '') != 'deleted'"):
        snap[p].update(x for x in (k, d) if x)
    out = {}
    for p, sends in sent.items():
        if p in busy_dates:
            continue
        dedup = _b64_hash(bytes.fromhex(sha[p])) if sha.get(p) else ""
        if dedup and dedup in busy_reclaim:
            continue  # Free storage is replacing it right now
        where = []
        for a, key, up in sends:
            lib = libs.get(a)
            look = [key, dedup, *snap.get(p, ())]
            fix = live.get(p, {}).get(a)
            if fix and fix[0] in ("done", "uploaded", "redate"):
                look = [fix[1], fix[2]]  # sent inside one motion photo: that is what to look for
            elif fix and fix[0] not in ("skipped", "failed"):
                lib = None  # being joined into one motion photo
            look += [freed[x] for x in look if x in freed]
            look = [x for x in look if x]
            if lib is None or up >= refreshed.get(a, 0) or not look:
                where.append((a, "unknown", 0, []))
                continue
            keys, dedups, trashed = lib
            here = [keys[x] for x in look if x in keys] + [x for x in look if x in dedups]
            if here:
                where.append((a, "present", 0, list(dict.fromkeys(here))))
            elif any(x in ours.get(a, ()) for x in look) or (p in cid_of and not fix):
                where.append((a, "ours", 0, []))  # GP Sync removed it itself
            else:
                trash = max((trashed.get(x, 0) for x in look), default=0)
                where.append((a, "trash" if trash else "deleted", trash, []))
        out[p] = where
    return out


def gone_check():
    """Note files newly deleted in Google Photos (gone_seen: no sync uploads them again) and log them;
    forget the ones back in Google (restored from its Trash). Returns {path: where} of files deleted
    in at least one account (see _gone_scan)."""
    with _gone_lock:
        scanned = _gone_scan()
        now = time.time()
        seen = {(p, a): by for p, a, by in q("SELECT path, account, by_gp FROM gone_seen")}
        # Gone for good without passing through Google's Trash (while GP Sync watched): not the user.
        for p, ws in scanned.items():
            scanned[p] = [
                (a, "ours", 0, d) if st_ == "deleted" and (p, a) not in seen else (a, st_, t, d) for a, st_, t, d in ws
            ]
        ours_rows = [(p, w[0]) for p, ws in scanned.items() for w in ws if w[1] == "ours" and (p, w[0]) in seen]
        qmany("DELETE FROM gone_seen WHERE path=? AND account=? AND by_gp=0", ours_rows)
        seen = {k: v for k, v in seen.items() if k not in set(ours_rows) or v}
        gone_now = {(p, w[0]): w for p, ws in scanned.items() for w in ws if w[1] in ("trash", "deleted")}
        here = {p: os.path.exists(p) for p, _a in gone_now}
        gone_now = {k: w for k, w in gone_now.items() if here[k[0]]}  # gone here too: nothing to note
        back = [(p, w[0]) for p, ws in scanned.items() for w in ws if w[1] == "present" and (p, w[0]) in seen]
        qmany("DELETE FROM gone_seen WHERE path=? AND account=?", back)
        new = [(p, a, w[1], w[2], now) for (p, a), w in gone_now.items() if (p, a) not in seen and w[1] == "trash"]
        qmany("INSERT OR IGNORE INTO gone_seen (path, account, state, trash, seen, by_gp) VALUES (?,?,?,?,?,0)", new)
        by_account = collections.defaultdict(list)
        for p, a, *_ in new:
            by_account[a].append(p)
        for a, paths in by_account.items():
            if len(paths) <= GONE_LOG_EACH:
                for p in paths:
                    log(f"{rel(p)} was deleted in Google Photos ({a})", "gone", rel(p))
            else:
                log(f"{len(paths)} files were deleted in Google Photos ({a}): see Deleted in Google", "gone")
        found = {p: ws for p, ws in scanned.items() if any(w[1] in ("trash", "deleted") for w in ws)}
        if new or ours_rows:
            notify_change()
        kept = {p for (p,) in q("SELECT path FROM gone_kept")}
        count = sum(1 for p in found if p not in kept and here.get(p))
        if new or back or state.get("gone") != count:
            state["gone"] = count
            notify_change()
        return found


def gone_items(found=None):
    """Files here that were deleted in Google Photos in at least one account: [{path, name, kind, size,
    mtime, accounts: [{account, state, trash}], trashed, everywhere, writable, in_google}]."""
    found = gone_check() if found is None else found
    kept = {p for (p,) in q("SELECT path FROM gone_kept")}
    seen = {(p, a): (t, by) for p, a, t, by in q("SELECT path, account, seen, by_gp FROM gone_seen")}
    out = []
    for p, where in found.items():
        if p in kept:
            continue
        try:
            st = os.stat(p)
        except OSError:
            continue  # not here any more: nothing to delete
        name = rel(p)
        accs = [
            {
                "account": a,
                "state": s,
                "trash": t,
                "seen": seen.get((p, a), (0, 0))[0],
                "by_gp": bool(seen.get((p, a), (0, 0))[1]),
            }
            for a, s, t, _ in where
        ]
        out.append(
            {
                "path": name,
                "name": Path(p).name,
                "kind": "video" if ext(name) in VIDEO_EXTS else "photo",
                "size": st.st_size,
                "mtime": st.st_mtime,
                "accounts": accs,
                "trashed": max((x["trash"] for x in accs), default=0),
                "seen": max((x["seen"] for x in accs), default=0),
                "everywhere": all(x["state"] in ("trash", "deleted") for x in accs),
                "in_google": [x["account"] for x in accs if x["state"] == "present"],
                "writable": _gone_target(p) is not None,
                "_abs": p,
                "_dedups": {a: d for a, s, _t, d in where if s == "present"},
            }
        )
    out.sort(key=lambda i: (-i["seen"], -i["trashed"], -i["mtime"], i["path"]))
    return out


def gone_report():
    items = gone_items()
    shown = items[:GONE_LIMIT]
    accs = [a for a, _ in accounts()]
    return {
        "items": [{k: v for k, v in i.items() if not k.startswith("_")} for i in shown],
        "total": len(items),
        "bytes": sum(i["size"] for i in items),
        "everywhere": sum(1 for i in items if i["everywhere"]),
        "in_google": sum(1 for i in items if i["in_google"]),
        "writable": sum(1 for i in items if i["writable"]),
        "kept": q("SELECT COUNT(*) FROM gone_kept")[0][0],
        "read": {a: float(meta_get(f"library_refreshed:{a}") or 0) for a in accs},
        "refreshing": sorted(set(accs) & (_refreshing | set(_refresh_requests))),
        "read_only": not os.access(MEDIA, os.W_OK),
        "upload_folder": upload_folder_name(),
    }


def gone_delete(names, local=True, google=False, make_client=None):
    """For files deleted in Google Photos in at least one account: move them to Google's Trash in the
    accounts that still have them (google), and delete them here (local). Each is checked again first:
    a file not deleted in any account is never touched. Returns {deleted, bytes, trashed, failed}."""
    make_client = make_client or _reclaim_client
    wanted = set(names)
    found = {i["path"]: i for i in gone_items() if i["path"] in wanted}
    deleted, freed, failed = [], 0, []
    trashed = 0
    if google:
        per_account = collections.defaultdict(list)  # account -> [(item, dedups)]
        for name in names:
            i = found.get(name)
            for a, ds in (i or {}).get("_dedups", {}).items():
                per_account[a].append((i, ds))
        for a, todo in per_account.items():
            dedups = list(dict.fromkeys(d for _, ds in todo for d in ds))
            try:
                client = make_client(a)
                for k in range(0, len(dedups), 100):
                    client.api.move_remote_media_to_trash(dedups[k : k + 100])
            except Exception as e:
                for i, _ in todo:
                    failed.append({"path": i["path"], "error": f"{a}: {type(e).__name__}: {e}"[:200]})
                    found.pop(i["path"], None)  # not deleted here either: Google still has it
                continue
            now = time.time()  # noted as deleted at the user's request: not logged as deleted by them
            qmany(
                "INSERT OR REPLACE INTO gone_seen (path, account, state, trash, seen, by_gp) "
                "VALUES (?,?,'trash',?,?,1)",
                [(i["_abs"], a, now, now) for i, _ in todo],
            )
            trashed += len(todo)
            log(f"Moved {len(todo)} file(s) to Google's Trash in {a}: they were deleted in another account", "deleted")
            if a not in _refresh_requests:
                _refresh_requests.append(a)
        reclaim_wake.set()
    if local:
        for name in names:
            i = found.get(name)
            if not i:
                if not any(f["path"] == name for f in failed):
                    failed.append({"path": name, "error": "It wasn't deleted in Google Photos, or it isn't here"})
                continue
            target = _gone_target(i["_abs"])
            if target is None:
                failed.append({"path": name, "error": "GP Sync can't write to this folder (it is read-only)"})
                continue
            try:
                target.unlink()
            except OSError as e:
                failed.append({"path": name, "error": f"{type(e).__name__}: {e.strerror or e}"[:200]})
                continue
            p = i["_abs"]
            for table in ("files", "copies", "hashes", "live_ids", "gone_seen", "gone_kept"):
                q(f"DELETE FROM {table} WHERE path=?", (p,))
            deleted.append(name)
            freed += i["size"]
            log(f"Deleted {name} here: it was deleted in Google Photos", "removed", name)
    if deleted or trashed:
        notify_change()
    return {"deleted": len(deleted), "bytes": freed, "trashed": trashed, "failed": failed}


def gone_keep(names, keep=True):
    """Keep files here although they were deleted in Google Photos: they leave the list but are still
    never uploaded again (keep=False puts them back on the list)."""
    rows = [(str(MEDIA / n),) for n in names if clean_folder(n)]
    if keep:
        qmany("INSERT OR IGNORE INTO gone_kept (path, added) VALUES (?, strftime('%s','now'))", rows)
    else:
        qmany("DELETE FROM gone_kept WHERE path=?", rows)
    return {"ok": True, "count": len(rows)}


def gone_migrate():
    """Once: 1.9.4 also noted items gone for good that it never saw in Google's Trash (Free storage's
    replacements and the like). Only the Trash counts now, so those notes go."""
    if not meta_get("gone_trash_only"):
        q("DELETE FROM gone_seen WHERE state='deleted' AND by_gp=0")
        meta_set("gone_trash_only", "1")


def gone_due(account):
    """True when the account's library list was read before but not for GONE_REFRESH seconds."""
    if not _library_db(account).exists():
        return False
    return time.time() - float(meta_get(f"library_refreshed:{account}") or 0) > GONE_REFRESH
