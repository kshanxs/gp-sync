"""The background worker that runs each account's jobs in turn: free storage, dates, Live Photos, copies."""

import collections
import concurrent.futures
import contextlib
import sys
import time
from pathlib import Path

import media
import pace
from albums import _b64_hash, _refresh_requests
from date_fixes import datefix_step, dates_state, sources_step, undated_album_step
from deleted_in_google import gone_check, gone_due, gone_migrate
from downloads import COPY_UNUSABLE, NOT_ORIGINAL, Lanes, _download, reclaim_state
from google_accounts import accounts
from google_library import (
    _delete_in_google,
    _digest,
    _is_hash,
    _library_rows,
    _reclaim_client,
    _refresh_lock,
    _refreshing,
    _reupload,
    outage_kind,
    reclaim_wake,
    update_library,
)
from live_photos import fix_dict_key_failures, live_fix_step
from phone_uploads import fmt_bytes
from reclaim import (
    OURS_COUNT,
    RECLAIM_TYPES,
    _own_uploads_count,
    _reclaim_jobs_lock,
    _reclaim_working,
    _restore_details,
    _set_reclaim,
    auto_free_step,
    check_lanes,
    reclaim_blocked,
    reclaim_paused,
    reclaim_summary,
)
from settings import get_settings
from snap_memories import snapchat_work
from store import log, meta_get, meta_set, notify_change, q


def _is_missing(e):
    """True when Google says the item is gone (HTTP 404): a stale media key, or a duplicate of an
    item just freed. Freeing it is pointless, and it should not be treated as a failure."""
    import requests

    return isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code == 404


# Items being worked on, several per account at once (Settings: reclaim.workers). Each item's steps
# are saved as they happen, so a restart or an update resumes where it stopped.
_reclaim_pool = concurrent.futures.ThreadPoolExecutor(
    pace.MAX * 5, thread_name_prefix="free storage"
)  # up to pace.MAX per account, several accounts
_reclaim_jobs = {}  # (account, media key) -> Future


def _reclaim_item(account, row, make_client, out=None):
    """Move one item a step on, on a worker thread: download it, or replace it in Google.
    Returns True if it did something. `out["how"]` says how it went, for the pace."""
    key, dedup, name, size, taken, st_, local, fav, arch, cap, local_hash = row
    out = {} if out is None else out
    out["how"] = "ok"
    track = {"current": None}
    with _reclaim_jobs_lock:
        reclaim_state[account]["jobs"][key] = track
    try:
        client = make_client(account)
        if st_ == "queued":
            track["current"] = {"key": key, "step": "downloading", "done": 0, "total": size, "name": name}
            q("UPDATE reclaim SET started=COALESCE(started, ?) WHERE account=? AND media_key=?",
              (time.time(), account, key))  # fmt: skip
            use_copy = bool(q("SELECT use_copy FROM reclaim WHERE account=? AND media_key=?", (account, key))[0][0])
            path, got = _download(client, account, key, dedup, name, size, taken, track=track, use_copy=use_copy)
            _set_reclaim(account, key, "downloaded", local=str(path), local_hash="" if got == dedup else got,
                         downloaded_at=time.time())  # fmt: skip
            reclaim_state[account]["error"] = ""
            if not track.get("from_local"):
                edited = " (Google's edited copy)" if got != dedup else ""
                log(f"Downloaded {name} from Google ({fmt_bytes(size)}){edited} to free its storage", "downloaded")
            return True
        have = local_hash or dedup  # the file here: Google's original, or the copy Google serves now
        # Only real checksums: a broken one from Google's list is skipped (the file's own is used).
        hashes = [h for h in dict.fromkeys([dedup, have]) if _is_hash(h)]
        if not hashes:
            _set_reclaim(account, key, "failed", "Google gave no usable checksum for this item")
            return True
        found = {h: client.api.find_remote_media_by_hash(_digest(h)) for h in hashes}
        own = hashes[0]  # the original's checksum (the file's own when Google's is broken)
        # The original is there: by its own checksum, or found as itself by the copy's checksum.
        in_google = bool(found[own]) or key in found.values()
        # Another item with the copy's checksum: GP Sync's free upload from an earlier try (the
        # original was deleted, then the item was stopped before it was saved as uploaded).
        earlier = next((m for h, m in found.items() if m and h != own and m != key), None)
        if earlier and not in_google:
            quota_ = _library_rows(account, "SELECT quota_charged_bytes FROM remote_media WHERE media_key=?",
                                   (earlier,))  # fmt: skip
            if quota_ and not quota_[0][0]:  # it's free: only the check is left
                _restore_details(client, have, fav, arch, cap)
                _set_reclaim(account, key, "checking", "", new_key=earlier, checks=0, uploaded_at=time.time())
                check_lanes.wake([account])
                return True
            if quota_:
                _set_reclaim(account, key, "failed",
                             "Google already has this file as another item, which counts against storage")  # fmt: skip
                return True
            _set_reclaim(account, key, "in_google", "Google already has this file: waiting for its library list")
            with _refresh_lock:
                if account not in _refresh_requests:
                    _refresh_requests.append(account)  # read it, so the item is found next time
            return True
        if not _local_copy_ok(local, have):
            if in_google:  # the copy here is gone or damaged: download it again
                _set_reclaim(account, key, "queued", local="", local_hash="")
            else:
                _set_reclaim(account, key, "failed", "Google no longer has it and the copy here is gone")
            return True
        if in_google:
            # The copy here was just checked again, byte for byte: only now is Google's deleted.
            track["current"] = {"key": key, "step": "deleting", "done": 0, "total": size, "name": name}
            if not _delete_in_google(client, dedup, *hashes, media_key=key):
                _set_reclaim(account, key, "in_google", "Google hasn't deleted it yet: trying again soon")
                return True
            log(f"Deleted {name} in Google Photos ({account}) to upload it again for free", "deleted")
        track["current"] = {"key": key, "step": "uploading", "done": 0, "total": size, "name": name}
        # Google skips an upload it already has: an earlier try's upload stands in for it (checked).
        result = earlier or _reupload(client, Path(local), have, size, key, track, when=taken)
        if result is None:
            _set_reclaim(account, key, "in_google", "Google still has it: trying again soon")
            return True
        _restore_details(client, have, fav, arch, cap)
        _set_reclaim(account, key, "checking", new_key=result, checks=0, uploaded_at=time.time())
        check_lanes.wake([account])
        return True
    except Exception as e:
        out["how"] = pace.outcome(e)
        msg = f"{type(e).__name__}: {e}"[:300]
        print(f"Free storage: {name}: {msg}", file=sys.stderr, flush=True)
        if str(e) in (NOT_ORIGINAL, COPY_UNUSABLE):
            msg = str(e)  # GP Sync's own words: no error class in front
        if st_ == "queued":
            if outage := outage_kind(e):  # no internet or Google is down: try again in a minute
                reclaim_state[account]["error"] = outage
                # Dynamic and Google only asked to slow down: fewer at once, and on again soon.
                soon = out["how"] == "slow" and not pace.clamp(get_settings()["reclaim"]["workers"])
                reclaim_state[account]["outage_until"] = time.time() + (5 if soon else 60)
                return False
            if _is_missing(e):  # gone from Google (stale key, or a duplicate already freed): drop it
                q("DELETE FROM reclaim WHERE account=? AND media_key=?", (account, key))
                log(f"{name} is no longer in Google Photos, so it was skipped", "info")
                return True
            _set_reclaim(account, key, "failed", msg)
            return True
        _set_reclaim(account, key, st_, msg)  # tried again in 2 minutes
        return False
    finally:
        track["current"] = None
        with _reclaim_jobs_lock:
            reclaim_state[account]["jobs"].pop(key, None)


def _reclaim_finished(account, key, size=0, out=None, fixed=0):
    pace.get(account, "storage").finished(size, (out or {}).get("how", "error"), fixed)
    with _reclaim_jobs_lock:
        _reclaim_jobs.pop((account, key), None)
    notify_change()
    with contextlib.suppress(NameError):  # the account's lane can start the next item now
        account_lanes.nudge(account)


def reclaim_step(make_client=None, account=None, wait=True):
    """Start the next items (for one account, or all), up to Settings' reclaim.workers at once per
    account. `wait`: return once they finish (tests); the background lanes don't wait, and a
    finished item wakes its lane so the next one starts. Returns True if there was something to do."""
    make_client = make_client or _reclaim_client
    now = time.time()
    started = False
    rows = q(
        """SELECT account, media_key, dedup_key, name, size, taken, state, local, favorite, archived, caption,
                  local_hash FROM reclaim WHERE state IN ('queued', 'downloaded', 'in_google')
                  AND (? IS NULL OR account=?)
           ORDER BY state = 'queued', quota DESC""",
        (account, account),
    )
    fixed = get_settings()["reclaim"]["workers"]  # 0: dynamic (pace.py)
    per = {}  # account -> what holds it back, worked out once per step
    for acc, key, dedup, name, size, taken, st_, local, fav, arch, cap, local_hash in rows:
        if acc not in per:
            per[acc] = {"held": reclaim_paused(acc), "blocked": None, "ours": None, "gate": pace.get(acc, "storage")}
        p = per[acc]
        # As many at once as the pace allows; a big item waits while many bytes are moving, and
        # smaller ones behind it start meanwhile.
        if p["held"] or not p["gate"].can_start(size, fixed):
            continue
        with _reclaim_jobs_lock:
            if (acc, key) in _reclaim_jobs:
                continue
        if st_ == "queued":
            if now < reclaim_state[acc].get("outage_until", 0):
                continue  # Google or the internet was down a moment ago
            # Nothing can be replaced while GP Sync's own uploads count here: don't pile up downloads.
            if p["ours"] is None:
                p["ours"] = _own_uploads_count(acc)
            if p["ours"]:
                reclaim_state[acc]["error"] = OURS_COUNT
                continue
        else:
            if p["blocked"] is None:
                p["blocked"] = reclaim_blocked(acc)
            if p["blocked"] or now - _reclaim_checked.get(key, 0) < 100:
                continue  # tried less than 2 minutes ago
            _reclaim_checked[key] = now
            if p["ours"] is None:
                p["ours"] = _own_uploads_count(acc)
            if p["ours"]:
                _set_reclaim(acc, key, st_, OURS_COUNT)
                continue
        row = (key, dedup, name, size, taken, st_, local, fav, arch, cap, local_hash)
        out = {}
        p["gate"].started(size)
        with _reclaim_jobs_lock:
            fut = _reclaim_jobs[(acc, key)] = _reclaim_pool.submit(_reclaim_item, acc, row, make_client, out)
        fut.add_done_callback(lambda _f, a=acc, k=key, n=size, o=out: _reclaim_finished(a, k, n, o, fixed))
        started = True
    with _reclaim_jobs_lock:
        mine = [f for (a, _), f in _reclaim_jobs.items() if account is None or a == account]
    if not wait:
        return started or bool(mine)
    done, _ = concurrent.futures.wait(mine)
    return any(f.result() for f in done if not f.exception())


_reclaim_checked = {}  # media key -> when Google was last asked about it


def busy_account(kind="storage"):
    """The account a page opens on when none is named: one with work under way, else the main one."""
    accs = [a for a, _ in accounts()]
    if kind == "storage":
        busy = [a for a, v in reclaim_summary().items() if v["queued"] and not v["paused"]]
        busy.sort(key=lambda a: -len(_reclaim_working(a)))
    else:
        busy = [a for a, t in dates_state.items() if t.get("current")]
    return next((a for a in busy if a in accs), accs[0] if accs else "")


def _active_seconds(spans):
    """Time something was running, counting overlaps once: several items move at once, so adding up
    each item's own time would count the same minutes several times."""
    total, end = 0.0, None
    for start, stop in sorted(spans):
        if end is None or start > end:
            total += stop - start
            end = stop
        elif stop > end:
            total += stop - end
            end = stop
    return total


def freed_report(account, limit=1000):
    """What Free storage freed in an account: totals, time, per day, and each item, newest first."""
    tz = get_settings()["tz_offset_min"] * 60
    rows = q(
        """SELECT media_key, new_key, name, kind, quota, size, taken, started, COALESCE(finished, updated),
                  downloaded_at, uploaded_at
           FROM reclaim WHERE account=? AND state='done' ORDER BY COALESCE(finished, updated) DESC""",
        (account,),
    )
    kept = dict(q("SELECT media_key, id FROM downloads WHERE account=?", (account,)))
    kinds = {k: {"count": 0, "bytes": 0} for k in RECLAIM_TYPES}
    days, spans, durations, phases = {}, [], [], {"download": [], "upload": [], "check": []}
    day_spans = collections.defaultdict(list)
    items = []
    for old, new, name, kind, quota, size, taken, started, finished, got, sent in rows:
        k = kinds.get(kind) or kinds["photo"]
        k["count"] += 1
        k["bytes"] += quota or 0
        took = finished - started if started and finished and finished >= started else None
        if took is not None:
            spans.append((started, finished))
            durations.append((took, name, quota or 0))
            if started < (got or 0) <= (sent or 0) <= finished:  # each step, for items timed from 1.5.5
                phases["download"].append(got - started)
                phases["upload"].append(sent - got)
                phases["check"].append(finished - sent)
        if finished:
            day = time.strftime("%Y-%m-%d", time.gmtime(finished + tz))
            d = days.setdefault(day, {"day": day, "count": 0, "bytes": 0, "active": 0})
            d["count"] += 1
            d["bytes"] += quota or 0
            if took is not None:
                day_spans[day].append((started, finished))
        if len(items) < limit:
            items.append({"key": new or old, "old_key": old, "name": name, "kind": kind, "bytes": quota or 0,
                          "size": size or 0, "taken": taken, "finished": finished, "seconds": took,
                          "download": kept.get(new or ""),
                          "google_url": f"https://photos.google.com/photo/{new}" if new else ""})  # fmt: skip
    for day, sp in day_spans.items():
        days[day]["active"] = _active_seconds(sp)
    total = sum(k["bytes"] for k in kinds.values())
    active = _active_seconds(spans)
    timed_bytes = sum(b for _, _, b in durations)
    durations.sort()

    def item(d):
        return {"seconds": d[0], "name": d[1], "bytes": d[2]}

    return {
        "account": account,
        "count": len(rows),
        "bytes": total,
        "kinds": kinds,
        "seconds": sum(d[0] for d in durations),  # each item's own time, added up
        "active": active,  # time Free storage was actually running (overlaps counted once)
        "timed": len(durations),
        "timing": {
            "average": sum(d[0] for d in durations) / len(durations) if durations else 0,
            "median": durations[len(durations) // 2][0] if durations else 0,
            "fastest": [item(d) for d in durations[:5]],
            "slowest": [item(d) for d in durations[::-1][:5]],
            "rate": timed_bytes / active if active else 0,  # storage freed per second of running time
            "per_hour": len(durations) / (active / 3600) if active else 0,
            "phases": {k: (sum(v) / len(v) if v else None) for k, v in phases.items()},
            "phased": len(phases["download"]),
        },
        "first": rows[-1][8] if rows else None,
        "last": rows[0][8] if rows else None,
        "days": sorted(days.values(), key=lambda d: d["day"]),
        "items": items,
    }


def caption_repair_step(account, make_client=None):
    """Free storage and account copies used to set that "{}" as the caption of items they uploaded
    again. Clear it once on each of those items. Returns True if it did something."""
    make_client = make_client or _reclaim_client
    todo = [
        ("reclaim", key, have)
        for key, have in q(
            """SELECT media_key, COALESCE(NULLIF(local_hash, ''), dedup_key) FROM reclaim
               WHERE account=? AND state='done' AND caption LIKE '{%}' LIMIT 50""",
            (account,),
        )
    ] + [
        ("copyjobs", key, dedup)
        for key, dedup in q(
            """SELECT media_key, dedup_key FROM copyjobs
               WHERE dst=? AND state IN ('copied', 'done') AND caption LIKE '{%}' LIMIT 50""",
            (account,),
        )
    ]
    if not todo:
        return False
    client = make_client(account)
    for table, key, dedup in todo:
        try:
            client.api.set_item_caption(dedup_key=dedup, caption="")
        except Exception as e:
            if outage_kind(e):
                return False
            print(f"Captions: couldn't clear {key}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        who = "account" if table == "reclaim" else "dst"
        q(f"UPDATE {table} SET caption='' WHERE {who}=? AND media_key=?", (account, key))
    log(f'Cleared the stray "{{}}" caption on {len(todo)} re-uploaded item(s) ({account})', "info")
    return True


def _local_copy_ok(local, dedup):
    """The downloaded copy is still here and still exactly Google's original."""
    try:
        return bool(local) and Path(local).is_file() and _b64_hash(media.sha1_file(local)) == dedup
    except OSError:
        return False


def refresh_library(account, make_client=None):
    """Read the account's library list from Google (the first time can take a few minutes)."""
    _refreshing.add(account)
    reclaim_state[account]["error"] = ""
    notify_change()
    try:
        update_library((make_client or _reclaim_client)(account), account)
    except Exception as e:
        reclaim_state[account]["error"] = f"{type(e).__name__}: {e}"[:300]
    else:
        try:
            gone_check()
        except Exception as e:
            print(f"Deleted in Google: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    finally:
        _refreshing.discard(account)
        notify_change()


def _take_refresh(account):
    """True (once) if someone asked for this account's library to be read."""
    with _refresh_lock:
        if account not in _refresh_requests:
            return False
        while account in _refresh_requests:
            _refresh_requests.remove(account)
        return True


def _account_step(account):
    """One account's Google work: read its library when asked, free storage, fix dates."""
    busy = False
    while _take_refresh(account):
        refresh_library(account)
        busy = True
    if gone_due(account):  # notices files deleted in Google Photos without opening a page
        refresh_library(account)
    try:
        busy = auto_free_step(account) or busy
    except Exception as e:
        print(f"Auto free storage ({account}): {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    busy = reclaim_step(account=account, wait=False) or busy
    try:
        busy = caption_repair_step(account) or busy
    except Exception as e:
        print(f"Captions ({account}): {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    try:
        busy = snapchat_work(account) or busy
    except Exception as e:
        print(f"Snapchat ({account}): {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    try:
        busy = live_fix_step(account) or busy
    except Exception as e:
        print(f"Live Photos ({account}): {type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return datefix_step(only=account) or busy


account_lanes = Lanes("Google work", _account_step)


def reclaim_worker():
    """Keeps a lane per connected account going (free storage, fix dates, library reads, all side by
    side across accounts), and adds albums and captions for every account."""
    with contextlib.suppress(Exception):  # reset work cut short by a restart
        q("UPDATE reclaim SET state='queued' WHERE state='downloading'")
    with contextlib.suppress(Exception):  # the count of files deleted in Google Photos, for the menu
        gone_migrate()
        gone_check()
    with contextlib.suppress(Exception):
        # Items queued before 1.5.2 kept gpmc's "{}" (no caption) as their caption: drop it.
        q("UPDATE reclaim SET caption='' WHERE caption LIKE '{%}' AND state != 'done'")
        q("UPDATE copyjobs SET caption='' WHERE caption LIKE '{%}' AND state NOT IN ('copied', 'done')")
        # Downloads refused before Google's second checksum was known: they can work now, once.
        if not meta_get("reclaim_requeued_edited"):
            q("""UPDATE reclaim SET state='queued', error='' WHERE state='failed'
                 AND error LIKE '%not exactly Google''s original%'""")
            meta_set("reclaim_requeued_edited", "1")
        # Downloads cut off by the network were failed for good before 1.6.0: they are tried again.
        q("""UPDATE reclaim SET state='queued', error='' WHERE state='failed' AND (error LIKE 'ChunkedEncodingError%'
             OR error LIKE 'ConnectionError%' OR error LIKE 'ReadTimeout%')""")
        q("UPDATE reclaim SET error=? WHERE state='failed' AND error LIKE '%not exactly Google''s original%'",
          (NOT_ORIGINAL,))  # fmt: skip
        q("UPDATE reclaim SET error=? WHERE state='failed' AND error=?",
          (NOT_ORIGINAL, f"RuntimeError: {NOT_ORIGINAL}"))  # fmt: skip
    with contextlib.suppress(Exception):
        # 1.9.0 noted some old videos' keys as empty, so they stayed visible: tidy those pairs again.
        if not meta_get("live_leftover_videos"):
            q("""UPDATE live_fix SET state='uploaded' WHERE state='done' AND old_still IS NOT NULL
                 AND COALESCE(old_mov, '')=''""")
            meta_set("live_leftover_videos", "1")
        # 1.9.0-1.9.2 made JPEG copies with an MP4 inside: every Live Photo is made again from the two
        # originals; the older motion photo is replaced once Google confirms the new one.
        if not meta_get("live_originals"):
            q("""UPDATE live_fix SET state='queued', error='', prev_motion=COALESCE(prev_motion, new_dedup)
                 WHERE COALESCE(fmt, 1)=1 AND state IN ('done', 'uploaded', 'held', 'failed')""")
            meta_set("live_originals", "1")
        # Photos that turned out to be PNGs inside failed before 1.9.3; they are left as they are.
        q("""UPDATE live_fix SET state='skipped', error=? WHERE state='failed' AND error LIKE '%broken box%'""",
          ("The photo is a PNG inside; a motion photo needs HEIC or JPEG, so it is left as it is",))  # fmt: skip
        # 1.9.1 couldn't copy a few iPhone videos into MP4 (a frame's timestamps out of order): try again.
        if not meta_get("dict_media_keys"):
            with contextlib.suppress(Exception):
                fix_dict_key_failures()
            meta_set("dict_media_keys", "1")
        if not meta_get("live_retry_mux"):
            q("UPDATE live_fix SET state='queued', error='' WHERE state='failed' AND error LIKE 'ArgumentError%'")
            meta_set("live_retry_mux", "1")
    while True:
        reclaim_wake.clear()
        account_lanes.wake(dict.fromkeys([*(a for a, _ in accounts()), *list(_refresh_requests)]))
        busy = False
        for step in (undated_album_step, sources_step):
            try:
                busy = step() or busy
            except Exception as e:
                print(f"Albums: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        reclaim_wake.wait(1 if busy else 120)
