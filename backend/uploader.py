"""The folder backup: scan the folders, then upload what is new to each account, side by side."""

import collections
import os
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path

import google_library
import livephoto
import media
import notify
import pace
import snapchat
from albums import _b64_hash, album_name, flush_albums
from alerts import alert
from config import DONE, EXTS, INTERVAL, MAX_ATTEMPTS, MEDIA, PAUSE_FILE, SETTLE, VIDEO_EXTS, ext, rel
from date_fixes import _is_snap, best_date, estimated_date, refresh_estimates, remember_sha1, source_facts
from google_accounts import accounts, folder_targets
from google_library import _reclaim_client, outage_kind
from live_photos import LIVE_DIR, _live_broken, _live_partner, _live_uploaded, date_facts, live_plan, uploads_paused
from metrics import add_stats, history
from pausing import paused_upload_accounts
from phone_uploads import fmt_bytes
from precheck import precheck_holds
from schedule import Throttle, next_window, upload_allowed
from settings import get_settings, skipped
from snap_memories import _snap, snapchat_forget, snapchat_load
from stats import save_upload
from store import STAT_COLUMNS, background_work, log, meta_get, meta_set, notify_change, q, sq, state, wake


def scan(st=None):
    """Count the library and return files that are new, changed or need another account.

    Returns [(path, size, mtime, account)] for files that finished copying."""
    st = st or get_settings()
    now = time.time()
    tmap = folder_targets(st)
    fmap = {t: (a[0] if a else "") for t, a in tmap.items()}
    known = {
        p: (s, m, status, a, acc)
        for p, s, m, status, a, acc in q("SELECT path,size,mtime,status,attempts,account FROM files")
    }
    known_copies = {
        (p, acc): (s, m, status, a)
        for p, acc, s, m, status, a in q("SELECT path,account,size,mtime,status,attempts FROM copies")
    }
    gone_paths = {p for (p,) in q("SELECT DISTINCT path FROM gone_seen")}  # deleted in Google: never sent again
    todo = []
    index = []
    copies_todo = []  # the same files for a folder's other accounts, after the main backup
    copied_ok = set()  # (relative path, extra account) already in that account
    skip_copy = set()  # (relative path, extra account) left out of the "Also in" percent
    copied_exists = set()  # of copied_ok: Google already had it
    copy_gave_up = set()  # of skip_copy: the copy failed too often
    lib = {
        "files": 0,
        "bytes": 0,
        "synced_files": 0,
        "synced_bytes": 0,
        "photos": 0,
        "photo_bytes": 0,
        "videos": 0,
        "video_bytes": 0,
        "types": {},  # extension -> [files, bytes]
    }
    folders = {
        t: {
            "files": 0,
            "bytes": 0,
            "synced_files": 0,
            "synced_bytes": 0,
            "account": a,
            "accounts": tmap[t],
            "copies": dict.fromkeys(tmap[t][1:], 0),  # extra account -> files copied there
        }
        for t, a in fmap.items()
    }
    # Snapchat memories, and files here they stand in for, are never backed up as they are: the
    # Snapchat page first looks for each one in Google (see "Snapchat memories").
    # Everything below a Snapchat export folder (one with the list, or the export script's marker)
    # waits for the list, wherever the folder is: a file the script just wrote isn't listed yet.
    snap_paths, snap_skip = set(_snap["paths"]), set(_snap["skip"])
    waiting_start = precheck_holds()  # (folder, account) checked first, or waiting to be started
    manifests, snap_roots, held, exporting = [], [], 0, []
    live_files = []  # (top folder, path, size, mtime) of stills and MOVs in backed-up folders
    for top, account in fmap.items():
        for root, dirs, names in os.walk(MEDIA / top):
            dirs[:] = sorted(d for d in dirs if not skipped(d))
            if snapchat.MANIFEST in names or snapchat.RUNNING in names:  # seen before the folders below it
                snap_roots.append(os.path.join(root, ""))
                if snapchat.RUNNING in names:
                    exporting.append(rel(root))
                if snapchat.MANIFEST in names:
                    manifests.append(os.path.join(root, snapchat.MANIFEST))
                    snap_paths |= snapchat_load(manifests[-1])
            in_export = any(os.path.join(root, "").startswith(r) for r in snap_roots)
            for name in sorted(names):
                if ext(name) not in EXTS or skipped(name):
                    continue
                path = os.path.join(root, name)
                try:
                    fst = os.stat(path)
                except OSError:
                    continue
                if fst.st_size == 0:
                    continue
                f = folders[top]
                f["files"] += 1
                f["bytes"] += fst.st_size
                row = known.get(path)
                index.append(
                    (
                        rel(path),
                        ext(name) in VIDEO_EXTS,
                        fst.st_size,
                        added_time(fst),
                        bool(account)
                        and bool(row)
                        and row[0] == fst.st_size
                        and row[1] == fst.st_mtime
                        and row[2] in DONE
                        and row[4] in (account, None),
                        fst.st_mtime,
                    )
                )
                if not account:
                    continue  # folder not backed up
                if ext(name) in livephoto.STILL_EXTS or ext(name) in livephoto.VIDEO_EXTS:
                    live_files.append((top, path, fst.st_size, fst.st_mtime))
                lib["files"] += 1
                lib["bytes"] += fst.st_size
                e = ext(name)
                kind = "video" if e in VIDEO_EXTS else "photo"
                lib[kind + "s"] += 1
                lib[kind + "_bytes"] += fst.st_size
                t = lib["types"].setdefault(e, [0, 0])
                t[0] += 1
                t[1] += fst.st_size
                if path in snap_paths or path in snap_skip or in_export:
                    held += in_export and path not in snap_paths
                    # Not a folder copy: Snapchat sends these itself. Leave them out of "Also in".
                    for extra in tmap[top][1:]:
                        skip_copy.add((rel(path), extra))
                    if row and row[2] in DONE:
                        for d in (lib, f):
                            d["synced_files"] += 1
                            d["synced_bytes"] += fst.st_size
                    continue
                if path in gone_paths:  # deleted in Google Photos: no account gets it again
                    for extra in tmap[top][1:]:
                        skip_copy.add((rel(path), extra))
                    for d in (lib, f):
                        d["synced_files"] += 1
                        d["synced_bytes"] += fst.st_size
                    continue
                settled = now - fst.st_mtime >= SETTLE
                for extra in tmap[top][1:]:
                    c = known_copies.get((path, extra))
                    if c and c[0] == fst.st_size and c[1] == fst.st_mtime:
                        if c[2] in DONE:
                            f["copies"][extra] += 1
                            copied_ok.add((rel(path), extra))
                            if c[2] == "exists":
                                copied_exists.add((rel(path), extra))
                            continue
                        if c[3] >= MAX_ATTEMPTS:
                            skip_copy.add((rel(path), extra))  # gave up: not a hole in the percent
                            copy_gave_up.add((rel(path), extra))
                            continue
                    elif c:  # file changed: copy it again
                        q("UPDATE copies SET attempts=0 WHERE path=? AND account=?", (path, extra))
                    if settled and (top, extra) not in waiting_start:
                        copies_todo.append((path, fst.st_size, fst.st_mtime, extra, True))
                if row and row[0] == fst.st_size and row[1] == fst.st_mtime and row[4] in (account, None):
                    if row[2] in DONE:
                        for d in (lib, f):
                            d["synced_files"] += 1
                            d["synced_bytes"] += fst.st_size
                        continue
                    if row[3] >= MAX_ATTEMPTS:
                        continue
                elif row:  # file changed, or its folder moved to another account: start over
                    q("UPDATE files SET attempts=0 WHERE path=?", (path,))
                if now - fst.st_mtime < SETTLE or (top, account) in waiting_start:
                    continue
                todo.append((path, fst.st_size, fst.st_mtime, account))
    try:
        todo, copies_todo = live_plan(live_files, todo, copies_todo, now)
    except Exception as e:  # never stop backups over Live Photos: the halves go up as two files
        print(f"Live Photos: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    prio = st.get("priority") or []
    if prio:  # folders picked to go first; the rest keeps its usual order
        todo.sort(key=lambda i: priority_rank(rel(i[0]), prio))
        copies_todo.sort(key=lambda i: priority_rank(rel(i[0]), prio))
    snapchat_forget(manifests)
    state["snap_held"], state["snap_exporting"] = held, exporting
    state["library"] = lib
    state["folders"] = folders
    state["index"] = index
    state["pending"] = [rel(p) for p, *_ in todo[:500]]
    state["copies_pending"] = len(copies_todo)
    state["copies_pending_by"] = dict(collections.Counter(i[3] for i in copies_todo))  # per extra account
    state["copied_ok"] = copied_ok
    state["skip_copy"] = skip_copy
    state["copied_exists"] = copied_exists
    state["copy_gave_up"] = copy_gave_up
    return todo + copies_todo


def priority_rank(name, prio):
    """Where a file goes in the upload order: its folder's place in the priority list, or last."""
    for i, p in enumerate(prio):
        if name == p or name.startswith(p + "/"):
            return i
    return len(prio)


class UploadQueue:
    """The files of one upload round. If the priority list changes while it runs, the files not
    sent yet are put in the new order at once (no need to wait for the next scan)."""

    def __init__(self, items):
        self.items = list(items)
        self.seen = None

    def __iter__(self):
        return self

    def __next__(self):
        if not self.items:
            raise StopIteration
        prio = get_settings().get("priority") or []
        if prio != self.seen:
            if self.seen is not None:
                self.items.sort(key=lambda i: priority_rank(rel(i[0]), prio))
                state["pending"] = [rel(p) for p, *_ in self.items[:500]]
            self.seen = prio
        return self.items.pop(0)


def added_time(fst):
    """When a file arrived on this machine. mtime is often the photo's own date (kept by
    copy tools), so use the inode change time when it is later."""
    return max(fst.st_mtime, fst.st_ctime)


_round_lock = threading.Lock()  # the round's counters, shared by every account's uploads


def _new_lane(todo, phase):
    copies = sum(1 for i in todo if len(i) > 4 and i[4])
    return {"phase": phase, "done": 0, "total": len(todo), "copies": copies, "copies_done": 0}


def uploading_now():
    """Every file uploading now, across accounts (a copy taken while the workers change it)."""
    with _round_lock:
        return list(state.get("uploading", {}).values())


def uploading_lanes():
    """How many accounts are uploading now: they share the one speed limit."""
    return max(1, sum(1 for lane in list(state["lanes"].values()) if lane.get("phase") == "uploading"))


def upload_all(client, todo, account="", st=None, lane=False):
    """Upload files for one account. Stops early for pause, schedule or outages.

    `lane`: run_round set up the round (totals, every account's lane) and other accounts may be
    uploading at the same time; otherwise this call is the whole round."""
    from rich.progress import Progress

    st = st or get_settings()
    if not account and todo and len(todo[0]) > 3:
        account = todo[0][3]  # every item in one call belongs to the same account
    if not lane:
        state.update(phase="uploading", done=0, total=len(todo))
        state["uploading"] = {}
        state["lanes"] = {}
    info = state["lanes"].get(account) or _new_lane(todo, "waiting")
    state["lanes"][account] = info
    info["phase"] = "uploading"
    queued = collections.defaultdict(list)
    rnd = {"files": 0, "bytes": 0}
    fixed = pace.clamp(st.get("upload_workers"))
    gate = pace.get(account, "upload")
    workers = fixed or pace.MAX  # threads; the pace decides how many run at a time
    items = UploadQueue(todo)
    retried = collections.Counter()  # files put back after Google asked to slow down
    lock = threading.RLock()  # counters, the queue and album batches are shared by the workers
    stop = threading.Event()  # pause, upload window or an outage: no new file starts

    def next_item():
        with lock:
            if stop.is_set():
                return None
            if uploads_paused(account):
                log(f"Paused uploads{f' to {account}' if account else ''}", "pause")
                stop.set()
                return None
            if not upload_allowed(st):
                log("Upload window closed; continuing when it opens", "pause")
                stop.set()
                return None
            return next(items, None)

    def run():
        while (item := next_item()) is not None:
            if not gate.wait(item[1], fixed, stop.is_set):
                with lock:
                    items.items.insert(0, item)
                return
            how = "error"
            try:
                how = one(*item)
            finally:
                gate.finished(item[1], how, fixed)

    def one(path, size, mtime, *rest):
        """Upload one file (on a worker thread when several run at once)."""
        copy = len(rest) > 1 and rest[1]  # another account's copy, not the folder's main backup
        name = rel(path)
        cur = {
            "name": name,
            "bytes_done": 0,
            "bytes_total": size,
            "step": "hashing",
            "kind": "video" if ext(name) in VIDEO_EXTS else "photo",
            "account": account,
        }
        key_ = (account, name)  # two accounts may send the same file at once
        with _round_lock:
            state["current"] = cur
            state["uploading"][key_] = cur
        phases = []
        # The limit is shared by this account's workers and by every account uploading now.
        throttle = Throttle(lambda: st["speed_limit_mbps"] / (gate.allowed(fixed) * uploading_lanes()))
        started = time.monotonic()
        how = "ok"  # how it went, for the pace: ok, slow (Google asked to slow down) or error

        def progress(ev, cur=cur, phases=phases, throttle=throttle):
            phase = ev.get("phase")
            phases.append(phase)
            cur["step"] = phase
            if phase == "uploading":
                cur["bytes_done"] = ev.get("bytes_completed") or 0
                throttle(cur["bytes_done"])

        motion = None  # the joined Live Photo, when this still has its video here
        try:
            digest = media.sha1_file(path, on_progress=lambda n, cur=cur: cur.update(bytes_done=n))
            mov = _live_partner.get(path)
            if mov:
                try:
                    cur.update(step="joining", bytes_done=0)
                    motion = livephoto.build(path, mov, LIVE_DIR / "work" / f"{account}-{digest.hex()}")
                except Exception as e:
                    log(f"Couldn't join the Live Photo {name} with its video, so they go up as two files: "
                        f"{type(e).__name__}: {e}", "error", name)  # fmt: skip
                    _live_broken.add(path)
                    motion = None
            cur.update(step="checking", bytes_done=0)
            # No date inside the file: Google uses the one sent with the upload, so send the
            # best one known (a date the user picked, or the earliest identical copy here).
            when = None
            if date_facts(path, size, mtime) == 0:
                remember_sha1(path, digest.hex())
                # Labelled before upload, so a new Snapchat save gets its estimated date.
                if source_facts(path, size, mtime) and estimated_date(path) is None and _is_snap(path):
                    refresh_estimates()
                # A Live Photo's video knows when it was taken, to the second.
                when = (mov and livephoto.video_date(mov)) or best_date(path, size, mtime, digest.hex())[0]
            # Single-file upload raises on failure; the batch upload() only logs errors.
            # gpmc is pinned in pyproject.toml, so this internal method stays stable.
            send, send_digest = Path(path), digest
            if motion:
                send, send_digest = motion, media.sha1_file(motion)
                cur["bytes_total"] = motion.stat().st_size
            with Progress(disable=True) as bar, google_library.upload_date(client, when, mtime):
                result = client._upload_file(
                    send, send_digest, bar, force_upload=False, use_quota=False, saver=False,
                    progress_callback=progress,
                )  # fmt: skip
            key = next(iter(result.values()), "")
            if not key:
                raise RuntimeError("Google returned no media key")
            status = "exists" if "skipped" in phases else "uploaded"
            if motion:
                _live_uploaded(path, mov, account, copy, key, status, _b64_hash(send_digest))
            if copy:
                q(
                    """INSERT OR REPLACE INTO copies
                       (path, account, size, mtime, status, media_key, error, attempts, updated)
                       VALUES (?,?,?,?,?,?,'',0,?)""",
                    (path, account, size, mtime, status, key, time.time()),
                )
                with _round_lock:
                    copied = state["folders"].get(name.split("/", 1)[0], {}).get("copies")
                    if copied is not None and account in copied:
                        copied[account] += 1
                    ok_set = state.get("copied_ok")
                    if ok_set is not None:
                        ok_set.add((name, account))
                    if status == "exists" and state.get("copied_exists") is not None:
                        state["copied_exists"].add((name, account))
            else:
                q(
                    """INSERT OR REPLACE INTO files
                       (path, size, mtime, status, media_key, error, attempts, updated, account, sha1)
                       VALUES (?,?,?,?,?,'',0,?,?,?)""",
                    (path, size, mtime, status, key, time.time(), account, digest.hex()),
                )
                with _round_lock:
                    for d in (state["library"], state["folders"].get(name.split("/", 1)[0])):
                        if d is not None and "synced_files" in d:
                            d["synced_files"] += 1
                            d["synced_bytes"] += size
                if when is not None and status == "uploaded":
                    sq("UPDATE media_dates SET sent=? WHERE path=?", (int(when), path))
            state["login_failed"].discard(account)
            if (album := album_name(path, st["albums"])) is not None:
                with lock:
                    queued[album].append(key)
                    if len(queued[album]) >= 100:
                        flush_albums(client, account, queued)
            ms = int((time.monotonic() - started) * 1000)
            save_upload(name, cur["kind"], size, ms, status, account)
            if status == "uploaded":
                with _round_lock:  # the session is counted across accounts
                    state["session"]["uploaded_files"] += 1
                    state["session"]["uploaded_bytes"] += size
                    rnd["files"] += 1
                    rnd["bytes"] += size
                if cur["kind"] == "video":
                    add_stats(videos=1, video_bytes=size, video_ms=ms)
                else:
                    add_stats(photos=1, photo_bytes=size, photo_ms=ms)
                to = f" to {account}" if copy else ""
                log(f"Uploaded {name}{to} ({fmt_bytes(size)} in {fmt_secs(ms / 1000)})", "uploaded", name)
            else:
                add_stats(existing=1)
                log(f"Already in Google Photos{f' ({account})' if copy else ''}: {name}", "exists", name)
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:500]
            problem = outage_kind(e)
            how = pace.outcome(e)
            if how == "slow" and not fixed and gate.limit > pace.MIN and retried[path] < 3:
                # Dynamic: Google asked to slow down. Fewer run at once from now on, and this file
                # goes back in the queue instead of stopping the round.
                retried[path] += 1
                with lock:
                    items.items.insert(0, (path, size, mtime, *rest))
                log(f"Google asked to slow down: fewer files at once ({name} goes again)", "info")
                return how
            if problem:
                # Not this file's fault: stop the round and try again later without
                # using up the file's retries.
                with lock:
                    first = not stop.is_set()
                    stop.set()
                if first:
                    state["error"] = problem if not account else f"{account}: {problem}"
                    log(f"Stopped this round: {state['error']}", "error")
                if first and "login" in problem and account not in state["login_failed"]:
                    state["login_failed"].add(account)
                    alert("GP Sync: login rejected", f"{account}: {problem}", "warning", "on_login")
                return how
            attempts = (
                q(
                    """INSERT INTO copies (path,account,size,mtime,status,error,attempts,updated)
                   VALUES (?,?,?,?,'failed',?,1,?)
                   ON CONFLICT(path, account) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
                   status='failed', error=excluded.error, attempts=copies.attempts+1, updated=excluded.updated
                   RETURNING attempts""",
                    (path, account, size, mtime, err, time.time()),
                )[0][0]
                if copy
                else q(
                    """INSERT INTO files (path,size,mtime,status,error,attempts,updated,account)
                   VALUES (?,?,?,'failed',?,1,?,?)
                   ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, status='failed',
                   error=excluded.error, attempts=files.attempts+1, updated=excluded.updated,
                   account=excluded.account
                   RETURNING attempts""",
                    (path, size, mtime, err, time.time(), account),
                )[0][0]
            )
            add_stats(failed=1)
            save_upload(name, cur["kind"], size, int((time.monotonic() - started) * 1000), "failed", account)
            log(f"Failed {name}{f' ({account})' if copy else ''}: {err}", "failed", name)
            if attempts >= MAX_ATTEMPTS:
                alert("GP Sync: gave up on a file", f"{name}\n{err}", "x", "on_gave_up")
        finally:
            if motion:
                shutil.rmtree(motion.parent, ignore_errors=True)
            with _round_lock:
                state["uploading"].pop(key_, None)
                state["current"] = next(iter(state["uploading"].values()), None)
        with _round_lock:
            state["done"] += 1
            info["done"] += 1
            # A failed copy is still owed. Counting it down here made "copies left" hit zero
            # until the next scan put it back.
            if copy and how == "ok":
                info["copies_done"] += 1
                state["copies_pending"] = max(0, state.get("copies_pending", 0) - 1)
                by = state.setdefault("copies_pending_by", {})
                by[account] = max(0, by.get(account, 0) - 1)
        return how

    try:
        if workers == 1:
            run()
        else:  # several files at once, each on its own thread, sharing the account's login
            threads = [threading.Thread(target=run, daemon=True, name=f"upload {n}") for n in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    finally:
        with _round_lock:
            for k in [k for k in state["uploading"] if k[0] == account]:
                state["uploading"].pop(k, None)
            state["current"] = next(iter(state["uploading"].values()), None)
        info["phase"] = "stopped" if stop.is_set() else "done"
        flush_albums(client, account, queued)
        if rnd["files"] and rnd["files"] >= st["notify"]["round_min"]:
            alert(
                "GP Sync: backup done",
                f"Uploaded {rnd['files']} file(s), {fmt_bytes(rnd['bytes'])}" + (f" to {account}" if account else ""),
                "white_check_mark",
                "on_round",
            )


def fmt_secs(secs):
    secs = round(secs)
    if secs < 60:
        return f"{max(secs, 1)} s"
    if secs < 3600:
        return f"{secs // 60} min {secs % 60} s"
    return f"{secs // 3600} h {secs % 3600 // 60} min"


def run_round():
    """One scan and, if allowed, uploads for every account."""
    st = get_settings()
    accs = dict(accounts())
    state["phase"] = "scanning"
    notify_change()
    todo = scan(st)
    state["last_scan"] = time.time()
    state["lanes"] = {}
    if not accs or PAUSE_FILE.exists():
        # Counted the library, but nothing is uploaded until an account is connected or uploads resume.
        state.update(phase="setup" if not accs else "paused")
        if not accs:
            state["error"] = ""
        notify_change()
        return
    if todo and not upload_allowed(st):
        state["phase"] = "scheduled"
        state["next_window"] = next_window(st)
        return
    if todo:
        log(f"Found {len(todo)} new file(s)", "scan")
        state["error"] = ""
        by_account = collections.defaultdict(list)
        held = set(paused_upload_accounts())  # paused on their own on Sync: the others go on
        for item in todo:
            if item[3] in accs and item[3] not in held:
                by_account[item[3]].append(item)
        state.update(phase="uploading", done=0, total=sum(len(v) for v in by_account.values()))
        state["uploading"] = {}
        state["lanes"] = {a: _new_lane(items, "waiting") for a, items in by_account.items()}
        notify_change()

        def lane(account, items):
            # The account's one login, shared with its other work (gpmc renews it when due),
            # instead of signing in to Google again every round.
            upload_all(_reclaim_client(account), items, account, st, lane=True)

        def lane_thread(account, items):
            try:
                lane(account, items)
            except Exception as e:  # one account's trouble doesn't stop the others
                state["lanes"][account]["phase"] = "stopped"
                state["error"] = f"{account}: {type(e).__name__}: {e}"
                traceback.print_exc()
                log(f"Backup to {account} stopped: {type(e).__name__}: {e}", "error")

        if not by_account:
            pass  # every account with files waiting is paused
        elif len(by_account) == 1:
            lane(*next(iter(by_account.items())))
        else:  # each account on its own threads, side by side, sharing the speed limit
            threads = [
                threading.Thread(target=lane_thread, args=(a, items), daemon=True, name=f"backup {a}")
                for a, items in by_account.items()
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    state["phase"] = "paused" if PAUSE_FILE.exists() else "scheduled" if not upload_allowed(st) else "idle"
    if todo:
        background_work.set()
        media.release_memory()
    notify_change()


def weekly_summary(force=False, now=None):
    """Every Monday from 09:00 (viewer's time zone): last week's totals to the alert channels."""
    st = get_settings()
    if not (force or st["notify"]["weekly"]) or not notify.channels(st["notify"]):
        return None
    now = now or time.time()
    offset = st["tz_offset_min"] * 60
    local_day = int((now + offset) // 86400)
    monday = local_day - (local_day + 3) % 7  # 1970-01-01 was a Thursday
    due = monday * 86400 - offset + 9 * 3600
    if not force and (now < due or float(meta_get("weekly_sent") or 0) >= due):
        return None
    days = {d["day"]: d for d in history(8, st["tz_offset_min"])["data"]}
    week = [days.get(time.strftime("%Y-%m-%d", time.gmtime((monday - i) * 86400)), {}) for i in range(1, 8)]
    s = {c: sum(d.get(c, 0) for d in week) for c in STAT_COLUMNS}
    message = (
        f"Last week: {s['photos']} photos and {s['videos']} videos backed up "
        f"({fmt_bytes(s['photo_bytes'] + s['video_bytes'])}).\n"
        f"Network: {fmt_bytes(s['net_sent'])} sent, {fmt_bytes(s['net_received'])} received.\n"
        f"Library: {state['library']['synced_files']} of {state['library']['files']} files backed up."
    )
    meta_set("weekly_sent", str(now))
    alert("GP Sync: weekly summary", message, "bar_chart")
    return message


def worker():
    while True:
        try:
            run_round()
            weekly_summary()
        except Exception as e:
            state.update(phase="error", error=f"{type(e).__name__}: {e}")
            traceback.print_exc()
            log("Error: " + traceback.format_exc().strip().splitlines()[-1], "error")
        wait = INTERVAL
        if state["phase"] == "scheduled" and state["next_window"]:
            wait = max(30, min(INTERVAL, state["next_window"] - time.time() + 5))
        wake.wait(wait)
        wake.clear()
