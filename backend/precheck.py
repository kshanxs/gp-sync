"""Check first, then sync: when an account is added to a folder, find what its library already has."""

import concurrent.futures
import os
import sys
import threading
import time

import media
from albums import _VISIBLE, _b64_hash
from config import MEDIA, PAUSE_FILE
from google_accounts import folder_targets
from google_library import _library_rows, _reclaim_client, outage_kind, update_library
from live_photos import uploads_paused
from store import log, notify_change, q, qmany, state, wake

PRECHECK_NOTE = "Found in Google by the check before syncing"
precheck_wake = threading.Event()
precheck_live = {}  # "folder|account" -> {"done", "total"} while comparing
# Files read at once to fingerprint them: a few, so a disk keeps busy without being swamped.
CHECK_READERS = max(2, min(4, os.cpu_count() or 1))
# One comparison at a time: two accounts added to the same folder would otherwise both read every
# file; the second finds them in the cache. Library reads (the Google part) still run side by side.
_compare_lock = threading.Lock()


def precheck_holds():
    """(folder, account) pairs whose files aren't sent yet: being checked, or checked and waiting."""
    return {(f, a) for f, a in q("SELECT folder, account FROM prechecks")}


def queue_prechecks(before, after):
    """Accounts newly added to a folder that already had one get a check; removed ones lose it."""
    now = time.time()
    added = 0
    for folder, accs in after.items():
        old = before.get(folder) or []
        for a in accs:
            if old and a not in old:
                q(
                    """INSERT OR REPLACE INTO prechecks (folder, account, state, total, matched, new, new_bytes,
                       error, added, finished) VALUES (?,?,'waiting',0,0,0,0,'',?,NULL)""",
                    (folder, a, now),
                )
                added += 1
    for folder, a in precheck_holds():
        if a not in (after.get(folder) or []):
            q("DELETE FROM prechecks WHERE folder=? AND account=?", (folder, a))
    if added:
        precheck_wake.set()
    return added


def precheck_start(account, folder=""):
    """Sync what a check left waiting (or sync without checking, after one failed)."""
    n = q("SELECT COUNT(*) FROM prechecks WHERE account=? AND (?='' OR folder=?)", (account, folder, folder))[0][0]
    q("DELETE FROM prechecks WHERE account=? AND (?='' OR folder=?)", (account, folder, folder))
    if n:
        log(f"Syncing to {account} after the check", "info")
        wake.set()
    return n


def precheck_retry(account, folder=""):
    """Check again after a failure."""
    q(
        "UPDATE prechecks SET state='waiting', error='' WHERE account=? AND state='failed' AND (?='' OR folder=?)",
        (account, folder, folder),
    )
    precheck_wake.set()


def precheck_list():
    """Every check, for the status: its state, counts, and progress while comparing."""
    out = []
    for folder, account, st, total, matched, new, new_bytes, error, added, finished in q(
        """SELECT folder, account, state, total, matched, new, new_bytes, error, added, finished
           FROM prechecks ORDER BY added"""
    ):
        live = precheck_live.get(f"{folder}|{account}") or {}
        out.append(
            {
                "folder": folder,
                "account": account,
                "state": st,
                "total": live.get("total", total),
                "done": live.get("done", total if st == "ready" else 0),
                "matched": matched,
                "new": new,
                "new_bytes": new_bytes,
                "error": error,
                "added": added,
                "finished": finished,
            }
        )
    return out


def _known_sha1(path, size, mtime, known):
    """The file's SHA-1 (hex) from the backup records or the cache, when the file is unchanged."""
    for src in known:
        h = src.get(path)
        if h and h[0] == size and h[1] == mtime and h[2]:
            return h[2]
    return None


def _read_sha1(path):
    try:
        return media.sha1_file(path).hex()
    except OSError:
        return None  # gone or unreadable since the scan


def run_precheck(folder, account, make_client=None, read=True):
    """Compare one folder with one account's Google library and record what it already has.
    read=False: the library was just read for another folder of the same account. True if done."""
    key = f"{folder}|{account}"

    def put(**kw):
        sets = ", ".join(f"{k}=?" for k in kw)
        q(f"UPDATE prechecks SET {sets} WHERE folder=? AND account=?", (*kw.values(), folder, account))
        notify_change()

    locked = False
    try:
        put(state="reading", error="")
        if read:
            update_library((make_client or _reclaim_client)(account), account)
        _compare_lock.acquire()
        locked = True
        put(state="comparing")
        prefix = folder + "/"
        skip = state.get("skip_copy") or ()
        entries = [e for e in state["index"] if e[0].startswith(prefix) and (e[0], account) not in skip]
        like = (str(MEDIA / prefix).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")) + "%"
        known = [
            {
                p: (sz, mt, h)
                for p, sz, mt, h in q(f"SELECT path, size, mtime, sha1 FROM {t} WHERE path LIKE ? ESCAPE '\\'", (like,))
            }
            for t in ("files", "hashes")
        ]
        digests = {}  # absolute path -> (size, mtime, sha1 hex)
        todo = []  # (path, size, mtime) still to read
        for e in entries:
            path = str(MEDIA / e[0])
            try:
                fst = os.stat(path)
            except OSError:
                continue  # gone since the scan
            h = _known_sha1(path, fst.st_size, fst.st_mtime, known)
            if h:
                digests[path] = (fst.st_size, fst.st_mtime, h)
            else:
                todo.append((path, fst.st_size, fst.st_mtime))
        live = precheck_live[key] = {"done": len(digests), "total": len(digests) + len(todo)}
        notify_change()
        fresh = []

        def keep():
            qmany("INSERT OR REPLACE INTO hashes (path, size, mtime, sha1) VALUES (?,?,?,?)", fresh)
            fresh.clear()
            notify_change()

        # Several files read at once; saved to the cache in batches.
        with concurrent.futures.ThreadPoolExecutor(CHECK_READERS, thread_name_prefix="check read") as pool:
            for (path, size, mtime), h in zip(todo, pool.map(_read_sha1, (t[0] for t in todo)), strict=True):
                live["done"] += 1
                if h:
                    digests[path] = (size, mtime, h)
                    fresh.append((path, size, mtime, h))
                if len(fresh) >= 200:
                    keep()
        keep()
        by_key = {_b64_hash(bytes.fromhex(h)): p for p, (_, _, h) in digests.items()}
        found = {}
        keys = list(by_key)
        for j in range(0, len(keys), 500):
            part = keys[j : j + 500]
            rows = _library_rows(
                account,
                f"SELECT dedup_key, media_key FROM remote_media WHERE dedup_key IN ({','.join('?' * len(part))}) "
                f"AND {_VISIBLE}",
                part,
            )
            if rows is None:
                raise RuntimeError("Couldn't read this account's library list")
            for dedup, media_key in rows:
                found.setdefault(by_key[dedup], media_key)
        targets = folder_targets().get(folder) or []
        main = bool(targets) and targets[0] == account
        now = time.time()
        if main:
            done = {
                p
                for (p,) in q(
                    "SELECT path FROM files WHERE status IN ('uploaded','exists') AND path LIKE ? ESCAPE '\\'", (like,)
                )
            }
        else:
            done = {
                p
                for (p,) in q(
                    "SELECT path FROM copies WHERE account=? AND status IN ('uploaded','exists') "
                    "AND path LIKE ? ESCAPE '\\'",
                    (account, like),
                )
            }
        rows = [(p, *digests[p], mk) for p, mk in found.items() if p not in done]  # not in its records yet
        if main:
            qmany(
                """INSERT OR REPLACE INTO files (path, size, mtime, status, media_key, error, attempts, updated,
                   account, sha1) VALUES (?,?,?,'exists',?,?,0,?,?,?)""",
                [(p, size, mtime, mk, PRECHECK_NOTE, now, account, h) for p, size, mtime, h, mk in rows],
            )
        else:
            qmany(
                """INSERT OR REPLACE INTO copies (path, account, size, mtime, status, media_key, error, attempts,
                   updated) VALUES (?,?,?,?,'exists',?,?,0,?)""",
                [(p, account, size, mtime, mk, PRECHECK_NOTE, now) for p, size, mtime, h, mk in rows],
            )
        new = [p for p in digests if p not in found and p not in done]
        put(
            state="ready",
            total=len(digests),
            matched=len(found),
            new=len(new),
            new_bytes=sum(digests[p][0] for p in new),
            finished=now,
        )
        log(f"Checked {folder} for {account}: {len(found)} already in Google, {len(new)} new to sync", "info")
        wake.set()  # a scan now shows the matches as already in Google
        return True
    except Exception as e:
        why = outage_kind(e).replace(" Will retry next scan.", "") or f"{type(e).__name__}: {e}"
        put(state="failed", error=why[:300])  # tried again from the page, not on its own
        return False
    finally:
        if locked:
            _compare_lock.release()
        precheck_live.pop(key, None)
        notify_change()


def _precheck_account(account, folders):
    """An account's waiting checks: its library is read once, for the first folder."""
    read = True
    for folder in folders:
        if run_precheck(folder, account, read=read):
            read = False


def precheck_worker():
    """Runs the waiting checks once the first scan has listed the files (not while paused): every
    account at once, each account's library read once for all its folders."""
    q("UPDATE prechecks SET state='waiting' WHERE state IN ('reading', 'comparing')")  # cut off by a restart
    while True:
        precheck_wake.wait(60)
        precheck_wake.clear()
        if not state["last_scan"] or PAUSE_FILE.exists():
            continue  # no file list yet, or paused: reading a library is Google work too
        by_account = {}
        for folder, account in q("SELECT folder, account FROM prechecks WHERE state='waiting' ORDER BY added"):
            if not uploads_paused(account):  # an account paused on its own waits too
                by_account.setdefault(account, []).append(folder)
        if not by_account:
            continue
        with concurrent.futures.ThreadPoolExecutor(len(by_account), thread_name_prefix="check") as pool:
            jobs = {pool.submit(_precheck_account, a, fs): a for a, fs in by_account.items()}
            for job, account in jobs.items():
                try:
                    job.result()
                except Exception as e:  # never let one account's checks stop the others
                    print(f"Check for {account}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
