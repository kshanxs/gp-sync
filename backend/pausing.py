"""Pausing: all work, one account's uploads, or one background job."""

from config import PAUSE_FILE
from date_fixes import dates_paused
from google_accounts import accounts
from google_library import reclaim_wake
from reclaim import copy_wake, mirror_wake, reclaim_paused
from snap_memories import snapchat_paused
from store import log, meta_get, meta_set, notify_change, state, wake


def paused_upload_accounts():
    """Accounts whose folder uploads are paused on their own (Sync's per-account Pause)."""
    if PAUSE_FILE.exists():
        return [a for a, _ in accounts()]
    return [a for a, _ in accounts() if meta_get(f"uploads_paused:{a}") == "1"]


def set_uploads_paused(account, paused):
    """Pause or resume one account's folder uploads. Kept in one of two shapes: every account paused
    is PAUSE_FILE (Pause all), anything less is a flag per paused account. Resuming one account
    while all are paused leaves the others paused."""
    accs = [a for a, _ in accounts()]
    held = set(paused_upload_accounts())
    held = held | {account} if paused else held - {account}
    if accs and held >= set(accs):
        PAUSE_FILE.touch()
        held = set()
    else:
        PAUSE_FILE.unlink(missing_ok=True)
    for a in accs:
        meta_set(f"uploads_paused:{a}", "1" if a in held else "0")
    log(f"Paused uploads to {account}" if paused else f"Resumed uploads to {account}",
        "pause" if paused else "resume")  # fmt: skip
    if not paused:
        wake.set()
    notify_change()


def pause_uploads(paused):
    """Sync's Pause all / Resume all: every account's folder uploads at once."""
    if paused:
        PAUSE_FILE.touch()
        if state["phase"] != "uploading":
            state["phase"] = "paused"
    else:
        PAUSE_FILE.unlink(missing_ok=True)
        for a, _ in accounts():
            meta_set(f"uploads_paused:{a}", "0")
        wake.set()


def all_paused():
    """Every job is paused: uploads, copies (and Keep in sync), and Free storage and Fix dates in
    every account. Each job keeps its own pause; Overview's Pause everything sets them all."""
    accs = [a for a, _ in accounts()]
    return (
        PAUSE_FILE.exists()
        and meta_get("copy_paused") == "1"
        and all(reclaim_paused(a) and dates_paused(a) for a in accs)
    )


def pause_all(paused):
    """Overview's Pause everything / Resume everything: sets every job's own pause."""
    flag = "1" if paused else "0"
    pause_uploads(paused)
    meta_set("copy_paused", flag)
    for a, _ in accounts():
        meta_set(f"reclaim_paused:{a}", flag)
        meta_set(f"dates_paused:{a}", flag)
    log("Paused everything: work under way finishes first" if paused else "Resumed everything",
        "pause" if paused else "resume")  # fmt: skip
    for ev in (wake, reclaim_wake, copy_wake, mirror_wake):
        ev.set()
    notify_change()


def jobs_paused():
    """Each job paused for every account (Overview's Jobs card shows Resume for it)."""
    accs = [a for a, _ in accounts()]
    return {
        "uploads": PAUSE_FILE.exists(),
        "freed": bool(accs) and all(reclaim_paused(a) for a in accs),
        "copied": meta_get("copy_paused") == "1",
        "fixed": bool(accs) and all(dates_paused(a) for a in accs),
        "snapchat": bool(accs) and all(snapchat_paused(a) for a in accs),
    }


def pause_job(job, paused):
    """Pause or resume one job in every account, from Overview's Jobs card. Work under way finishes
    its file or step first."""
    flag = "1" if paused else "0"
    accs = [a for a, _ in accounts()]
    if job == "uploads":
        pause_uploads(paused)
    elif job == "copied":
        meta_set("copy_paused", flag)
    else:
        prefix = {"freed": "reclaim_paused", "fixed": "dates_paused", "snapchat": "snap_paused"}[job]
        for a in accs:
            meta_set(f"{prefix}:{a}", flag)
    name = {"uploads": "uploads", "freed": "Free storage", "copied": "copies", "fixed": "date fixes",
            "snapchat": "Snapchat memories"}[job]  # fmt: skip
    log(f"Paused {name}: work under way finishes first" if paused else f"Resumed {name}",
        "pause" if paused else "resume")  # fmt: skip
    for ev in (wake, reclaim_wake, copy_wake, mirror_wake):
        ev.set()
    notify_change()


def split_pause():
    """1.5.8 paused every job with the uploads pause; since 1.5.9 each job has its own again. Keep
    what was paused then paused (once)."""
    if meta_get("pause_split"):
        return
    if PAUSE_FILE.exists():
        meta_set("copy_paused", "1")
        for a, _ in accounts():
            meta_set(f"reclaim_paused:{a}", "1")
            meta_set(f"dates_paused:{a}", "1")
    meta_set("pause_split", "1")
