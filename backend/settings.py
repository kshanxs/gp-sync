"""The user's settings (saved in state.db) and the time zone they are read in."""

import fnmatch
import json
import os
import time

import config
import pace
import provenance
from config import MAX_ACCOUNTS
from store import meta_get, meta_set

DEFAULT_SETTINGS = {
    "folders": None,  # {top folder: account email or ""}; None = Photos and Videos to the first account
    "schedule": {"enabled": False, "start": 1, "end": 7},  # local hours; may wrap past midnight
    "tz_offset_min": 0,  # minutes east of UTC now, worked out from the time zone below
    "timezone": "",  # IANA name chosen in Settings ("Asia/Kolkata"); "" = the system default
    "system_timezone": "",  # the dashboard device's zone, the system default when TZ isn't set
    "speed_limit_mbps": 0,  # 0 = no limit
    "upload_workers": 0,  # files uploaded at once per account: 0 dynamic (see pace.py), or 1 to 8
    "albums": "off",  # off | top (first subfolder) | parent (folder the file is in)
    "notify": {
        "ntfy_url": "",
        "ntfy_token": "",
        "telegram_token": "",
        "telegram_chat": "",
        "on_login": True,
        "on_gave_up": True,
        "on_round": True,
        "round_min": 20,
        "weekly": True,
    },
    "hash_existing": True,  # duplicate finder: fingerprint already uploaded files when idle
    "priority": [],  # folders whose files upload first ("Photos/iPhone"), in this order
    # Photos and videos with no date of their own (Snapchat saves, screenshots, chat pictures).
    # "asked" turns true once the user has seen the choice (first setup, or once after updating).
    "undated": {"album": True, "name": "Date unknown", "asked": False},
    # Where files came from (Sources page): what to do in Google with items saved from apps.
    # Nothing happens in Google until "asked" is true (the user has seen the choice).
    "sources": {
        "asked": False,
        "estimate_dates": True,  # give Snapchat saves their estimated date when uploading
        "snapchat": {"album": True, "album_name": "Snapchat", "caption": True, "archive": False},
        "instagram": {"album": True, "album_name": "Instagram", "caption": True, "archive": False},
        "tiktok": {"album": True, "album_name": "TikTok", "caption": True, "archive": False},
        "whatsapp": {"album": True, "album_name": "WhatsApp", "caption": True, "archive": False},
        "telegram": {"album": True, "album_name": "Telegram", "caption": True, "archive": False},
        "screenshot": {"album": False, "album_name": "Screenshots", "caption": False, "archive": False},
        "app_export": {"album": True, "album_name": "Saved from apps", "caption": False, "archive": False},
    },
    # Free storage: ask before each batch, keep the downloaded copies, how many items move at once,
    # and an optional album in Google for everything it freed (off: nothing is added to the library).
    # auto: new items that count against storage (a phone's Google Photos backup) are freed as they
    # arrive, in every account.
    "reclaim": {
        "confirm": True,
        "keep": False,
        "workers": 0,
        "album": False,
        "album_name": "Freed by GP Sync",
        "auto": False,
    },
}
# A fixed number of files at once goes up to pace.MANUAL_MAX; dynamic (0) up to pace.MAX, and slows
# down when Google asks (16 at once made Google refuse most requests).
RECLAIM_MAX_WORKERS = pace.MANUAL_MAX
UPLOAD_MAX_WORKERS = pace.MANUAL_MAX
UNDATED_ALBUM = "Date unknown"
SECRET_KEYS = ("ntfy_token", "telegram_token")


def _merge(base, extra):
    out = dict(base)
    for k, v in (extra or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _merge(out[k], v)
        elif k in out:
            out[k] = v
    return out


def _zone(name):
    """The ZoneInfo for an IANA name, or None when it's empty or unknown."""
    from zoneinfo import ZoneInfo

    if not name or not isinstance(name, str):
        return None
    try:
        return ZoneInfo(name)
    except (ValueError, OSError, KeyError):  # unknown name, or no time zone data
        return None


def system_timezone(st=None):
    """The system default: the TZ the app was started with, else the zone of the device the
    dashboard was last opened on (the app's container often runs in UTC without TZ). "" when
    neither is known: then the offset the dashboard saved is used as it is."""
    env = os.environ.get("TZ", "").lstrip(":")
    if _zone(env) and env not in ("UTC", "Etc/UTC"):
        return env
    st = st if st is not None else get_settings()
    return st.get("system_timezone") if _zone(st.get("system_timezone")) else ""


def timezone_name(st=None):
    """The time zone in use: the one chosen in Settings, else the system default."""
    st = st if st is not None else get_settings()
    return st["timezone"] if _zone(st.get("timezone")) else system_timezone(st)


def zone_offset_min(name, when=None):
    """Minutes east of UTC in a zone at `when` (default now), daylight saving included."""
    import datetime

    z = _zone(name)
    if z is None:
        return None
    moment = datetime.datetime.fromtimestamp(when if when is not None else time.time(), datetime.UTC)
    return int(z.utcoffset(moment).total_seconds() // 60)


def get_settings():
    try:
        saved = json.loads(meta_get("settings") or "{}")
    except ValueError:
        saved = {}
    st = _merge(json.loads(json.dumps(DEFAULT_SETTINGS)), saved)  # deep copy: never change the defaults
    # Days, upload hours and the weekly summary follow the chosen zone (or the system default).
    offset = zone_offset_min(timezone_name(st))
    if offset is not None:
        st["tz_offset_min"] = offset
    # 0 is dynamic; a fixed number stays within pace.MANUAL_MAX (some were saved up to 16).
    st["reclaim"]["workers"] = pace.clamp(st["reclaim"].get("workers"))
    st["upload_workers"] = pace.clamp(st.get("upload_workers"))
    return st


def update_settings(changes):
    """Merge `changes` into the saved settings, after checking the values. Returns the new settings."""
    if not isinstance(changes, dict):
        raise ValueError("Settings must be a JSON object")
    cur = get_settings()
    new = _merge(cur, changes)
    for key in ("notify", "schedule", "undated", "sources", "reclaim"):
        if not isinstance(new[key], dict):
            raise ValueError(f"{key} must be a JSON object")
    src = new["sources"]
    src["asked"], src["estimate_dates"] = bool(src["asked"]), bool(src["estimate_dates"])
    for key in provenance.APP_SOURCES:
        if not isinstance(src[key], dict):
            raise ValueError(f"sources.{key} must be a JSON object")
        e = src[key]
        e["album"], e["caption"], e["archive"] = bool(e["album"]), bool(e["caption"]), bool(e["archive"])
        default = DEFAULT_SETTINGS["sources"][key]["album_name"]
        e["album_name"] = " ".join(str(e["album_name"] or "").split())[:80] or default
    n, s = new["notify"], new["schedule"]
    notify_changes = changes.get("notify") if isinstance(changes.get("notify"), dict) else {}
    for key in SECRET_KEYS:  # empty secret in a change means "keep the saved one"
        if not notify_changes.get(key):
            n[key] = cur["notify"][key]
    s["start"], s["end"] = int(s["start"]) % 24, int(s["end"]) % 24
    s["enabled"] = bool(s["enabled"])
    new["tz_offset_min"] = max(-840, min(840, int(new["tz_offset_min"])))
    for key in ("timezone", "system_timezone"):
        new[key] = str(new.get(key) or "").strip()
        if new[key] and not _zone(new[key]):
            if key == "timezone":
                raise ValueError(f"Unknown time zone: {new[key]}")
            new[key] = cur[key]  # a device that reports a zone this server doesn't know: keep the last one
    new["speed_limit_mbps"] = max(0.0, float(new["speed_limit_mbps"] or 0))
    new["upload_workers"] = pace.clamp(new["upload_workers"])
    if new["albums"] not in ("off", "top", "parent"):
        new["albums"] = "off"
    n["round_min"] = max(1, int(n["round_min"]))
    u = new["undated"]
    u["album"], u["asked"] = bool(u["album"]), bool(u["asked"])
    u["name"] = " ".join(str(u["name"] or "").split())[:80] or UNDATED_ALBUM
    rc = new["reclaim"]
    rc["confirm"], rc["keep"], rc["album"] = bool(rc["confirm"]), bool(rc["keep"]), bool(rc["album"])
    rc["auto"] = bool(rc.get("auto"))
    rc["workers"] = pace.clamp(rc["workers"])
    rc["album_name"] = " ".join(str(rc["album_name"] or "").split())[:80] or "Freed by GP Sync"
    pr = new.get("priority") or []
    pr = [clean_folder(p) for p in (pr if isinstance(pr, list) else [])]
    new["priority"] = list(dict.fromkeys(p for p in pr if p))[:10]
    if new["folders"] is not None:
        # One account per folder, or a list (the first is the main one): up to MAX_ACCOUNTS.
        new["folders"] = {
            str(k): list(dict.fromkeys(a for a in _as_list(v) if a))[:MAX_ACCOUNTS]
            for k, v in dict(new["folders"]).items()
        }
    if n["ntfy_url"] and not n["ntfy_url"].startswith(("http://", "https://")):
        raise ValueError("The ntfy address must start with http:// or https://")
    meta_set("settings", json.dumps(new))
    return new


def public_settings():
    """Settings for the dashboard: secrets are never sent back, only whether they are set."""
    st = get_settings()
    for key in SECRET_KEYS:
        st["notify"][key + "_set"] = bool(st["notify"][key])
        st["notify"][key] = ""
    return st


def _as_list(value):
    """A folder's accounts as saved: one email (older settings) or a list of emails."""
    if not value:
        return []
    return [str(v) for v in value] if isinstance(value, (list, tuple)) else [str(value)]


def skipped(name):
    """Hidden, or matches an EXCLUDE pattern."""
    return name.startswith(".") or any(fnmatch.fnmatch(name, p) for p in config.EXCLUDE)


def clean_folder(path):
    """A folder path from the dashboard ("Photos/iPhone"), or None when it isn't safe."""
    parts = [p for p in str(path or "").replace("\\", "/").split("/") if p]
    if any(p in (".", "..") or skipped(p) for p in parts):
        return None
    return "/".join(parts)
