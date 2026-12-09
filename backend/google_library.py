"""Each account's Google Photos library: the gpmc client, the local copy of the library and its Trash."""

import base64
import contextlib
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

from google_accounts import _clients, _clients_lock, accounts
from store import log, meta_get, meta_set, q


def outage_kind(e):
    """Return a message if the error is about the login, network or Google, not the file."""
    import requests

    if isinstance(e, requests.HTTPError) and e.response is not None:
        code = e.response.status_code
        if code in (401, 403):
            return "Google rejected the login. Paste a fresh androidId= line."
        if code == 429 or code >= 500:
            return f"Google is busy or down (HTTP {code}). Will retry next scan."
    if isinstance(e, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)):
        return "No connection to Google. Will retry next scan."  # a connection that broke mid-download too
    if any(s in str(e) for s in ("BadAuthentication", "NeedsBrowser")):
        return "Google rejected the login. Paste a fresh androidId= line."
    return ""


GPMC_HOME = Path.home() / ".gpmc"  # where gpmc keeps its copy of each account's library list


def _library_db(account):
    return GPMC_HOME / account / "storage.db"


def _library_rows(account, sql, args=()):
    path = _library_db(account)
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


def _reclaim_client(account):
    from gpmc import Client

    auth = dict(accounts()).get(account)
    if not auth:
        raise RuntimeError(f"{account} is not connected")
    with _clients_lock:
        known = _clients.get(account)
        if not known or known[0] != auth:  # new, or the login was replaced
            known = _clients[account] = (auth, Client(auth_data=auth, log_level="WARNING"))
        return known[1]


_library_locks = {}
_library_locks_guard = threading.Lock()


def _library_lock(account):
    with _library_locks_guard:
        return _library_locks.setdefault(account, threading.Lock())


def update_library(client, account):
    """Bring this server's copy of the account's library list up to date. One read per account at a
    time: its workers (free storage, fix dates, copies) would otherwise write the same list at once."""
    with _library_lock(account):
        client.update_cache(show_progress=False)
        meta_set(f"library_refreshed:{account}", str(time.time()))
    try:
        empty_freed_trash(client, account)
    except Exception as e:
        if outage_kind(e):
            raise
        print(f"Free storage: emptying freed items from the Trash ({account}): {type(e).__name__}: {e}",
              file=sys.stderr, flush=True)  # fmt: skip


def _is_hash(dedup):
    """A real dedup key: a SHA-1 in URL-safe base64, 27 characters. Google's library list now and
    then has something else in its place (a structure written out as text, "{'14': ...}"); asking
    Google about that fails every time (400 Bad Request, or invalid base64)."""
    return bool(dedup) and re.fullmatch(r"[A-Za-z0-9_-]{27}", dedup) is not None


_items_cache = {}  # account -> (library file times, its items)


def _library_stamp(account):
    """What changes whenever the account's library list does (its files, and each library read)."""
    path = _library_db(account)
    try:
        files = tuple(
            (st.st_mtime_ns, st.st_size) for f in (path, Path(f"{path}-wal")) if f.exists() for st in [os.stat(f)]
        )
    except OSError:
        files = ()
    return (files, meta_get(f"library_refreshed:{account}")) if files else None


def _library_items(account):
    """The account's own items (not in the Trash or Locked folder), each once: (media_key, dedup_key,
    name, type, size, quota, taken). None when the library hasn't been read. Read again only when
    the library list changes: the Free storage page asks every few seconds."""
    stamp = _library_stamp(account)
    if stamp is None:
        return None
    cached = _items_cache.get(account)
    if cached and cached[0] == stamp:
        return cached[1]
    rows = _library_rows(
        account,
        # A file can be in the library more than once: the same bytes (same dedup_key) as separate
        # items, each with its own media key. Google charges every copy (Google One's total matches
        # only that way), and freeing deletes them all at once (Google deletes by dedup key). So each
        # file is listed once, as its canonical copy, with what all its copies cost.
        """SELECT media_key, dedup_key, file_name, type, size_bytes, quota_charged_bytes, utc_timestamp
           FROM remote_media WHERE origin = 'self' AND COALESCE(trash_timestamp, 0) = 0
           AND COALESCE(is_locked, 0) = 0 ORDER BY is_canonical DESC, content_version""",
    )
    if rows is None:
        return None
    first, items = {}, []
    for r in rows:
        if r[1] in first:
            i = first[r[1]]
            items[i] = (*items[i][:5], (items[i][5] or 0) + (r[5] or 0), items[i][6])
        else:
            first[r[1]] = len(items)
            items.append(tuple(r))
    _items_cache[account] = (stamp, items)
    return items


_trash_tried = {}  # (account, dedup key) -> when GP Sync last asked Google to empty it from the Trash
TRASH_RETRY = 3600


def _freed_in_trash(account, now=None):
    """Originals Free storage freed that still wait in Google's Trash (and count): their free copy
    is in the library, out of the Trash, with other bytes (another checksum) than the original, so
    deleting the original's checksum for good can't touch it. Each asked again at most once an hour."""
    now = time.time() if now is None else now
    trashed = _library_rows(
        account,
        """SELECT DISTINCT dedup_key FROM remote_media WHERE origin = 'self'
           AND COALESCE(trash_timestamp, 0) != 0""",
    )
    out = []
    for (d,) in trashed or []:
        if not _is_hash(d) or now - _trash_tried.get((account, d), now - TRASH_RETRY) < TRASH_RETRY:
            continue
        for (new_key,) in q("""SELECT new_key FROM reclaim WHERE account=? AND dedup_key=? AND state='done'
                               AND COALESCE(new_key, '') != ''""", (account, d)):  # fmt: skip
            copy = _library_rows(
                account,
                "SELECT dedup_key FROM remote_media WHERE media_key=? AND COALESCE(trash_timestamp, 0) = 0",
                (new_key,),
            )
            if copy and copy[0][0] and copy[0][0] != d:
                out.append(d)
                break
    return out


def empty_freed_trash(client, account, now=None):
    """Delete for good the freed originals left in Google's Trash. Returns how many were asked."""
    now = time.time() if now is None else now
    keys = _freed_in_trash(account, now)
    for i in range(0, len(keys), 50):
        part = keys[i : i + 50]
        client.api.delete_remote_media_permanently(part)
        for d in part:
            _trash_tried[(account, d)] = now
    if keys:
        log(f"Emptied {len(keys)} freed original(s) left in Google's Trash ({account}): they still counted", "deleted")
    return len(keys)


reclaim_wake = threading.Event()


_refreshing = set()  # accounts whose library list is being read


def _seconds(ts):
    ts = int(ts or 0)
    return ts / 1000 if ts > 10**11 else ts  # Google sends milliseconds


def _digest(dedup):
    return base64.urlsafe_b64decode(dedup + "=" * (-len(dedup) % 4))


def _reupload(client, path, dedup, size, key, track, when=None):
    """Upload the downloaded original the free way, dated `when` (unix seconds: the date Google
    showed for it, so items without a date inside keep their place in the timeline). Returns the new
    media key, or None if Google still has the old one (then nothing is uploaded)."""
    from rich.progress import Progress

    phases = []

    def progress(ev):
        phases.append(ev.get("phase"))
        if ev.get("phase") == "uploading":
            track["current"] = {
                **(track.get("current") or {}),
                "key": key,
                "step": "uploading",
                "done": ev.get("bytes_completed") or 0,
                "total": size,
            }

    digest = base64.urlsafe_b64decode(dedup + "=" * (-len(dedup) % 4))
    with Progress(disable=True) as bar, upload_date(client, when):
        result = client._upload_file(
            path, digest, bar, force_upload=False, use_quota=False, saver=False, progress_callback=progress
        )
    if "skipped" in phases:
        return None
    return next(iter(result.values()), "") or None


def _delete_in_google(client, dedup, *also, media_key=None):
    """Delete one item in Google Photos for good: into Google's Trash, then out of it (an item in the
    Trash would block the new upload). Only called once the original is safe here, checked byte for
    byte. Returns True once Google no longer has it, by its dedup key or the other checksums `also`.
    `media_key`: the original's key. Another item found by one of `also` (GP Sync's own free upload of
    an edited copy, from an earlier try) is then not taken for the original."""
    keys = [d for d in dict.fromkeys([dedup, *also]) if _is_hash(d)]
    if not keys:
        raise RuntimeError("Google gave no usable checksum for this item")

    def still_there(d):
        found = client.api.find_remote_media_by_hash(_digest(d))
        return bool(found) and (d == keys[0] or media_key is None or found == media_key)

    try:
        client.api.move_remote_media_to_trash([keys[0]])
    except Exception as e:  # already in the Trash (deleted by hand): deleting it from there still works
        if outage_kind(e):
            raise
    client.api.delete_remote_media_permanently([keys[0]])
    for wait in (0, 1, 2, 4):  # Google can take a moment to forget it
        time.sleep(wait)
        if not any(still_there(d) for d in keys):
            # Google can take a moment to put it in the Trash, and a delete sent before that does
            # nothing: the item then waits in the Trash, still counted (its checksum isn't found
            # there). So once more, now that it is there; empty_freed_trash catches what's left.
            try:
                client.api.delete_remote_media_permanently([keys[0]])
            except Exception as e:
                if outage_kind(e):
                    raise
            return True
    return False


_refresh_lock = threading.Lock()


_upload_when = threading.local()  # the date this thread's next commit sends, if any


@contextlib.contextmanager
def upload_date(client, when, mtime=None):
    """Upload with `when` (unix seconds) as the date, instead of the file's modified time that gpmc
    sends. One login (client) is shared by every worker of an account, which upload at the same
    time: the date is kept per thread, so it never reaches another worker's upload. Nothing changes
    when there is no date to send."""
    if when is None or (mtime is not None and int(when) == int(mtime)):
        yield
        return
    api = client.api
    original = getattr(api, "commit_upload", None)
    if original is None:  # not gpmc (tests): nothing to wrap
        yield
        return
    if not getattr(original, "_gp_dated", False):  # wrapped once, for good

        def commit(*args, **kwargs):
            when_ = getattr(_upload_when, "value", None)
            if when_ is not None:
                kwargs["upload_timestamp"] = int(when_)
            return original(*args, **kwargs)

        commit._gp_dated = True
        api.commit_upload = commit
    _upload_when.value = when
    try:
        yield
    finally:
        _upload_when.value = None


def _main_account(account):
    accs = accounts()
    return account or (accs[0][0] if accs else "")


# ---------------------------------------------------------------- Google's media keys, read right
# gpmc reads Google's answers without their schema (blackboxprotobuf), so a text field whose bytes
# happen to also read as a protobuf message comes back as a dict. A media key ("AF1Qip...") does that
# about once in a few thousand: the upload worked, but the key was a dict, so saving it failed and
# the file showed as failed. The type information that comes with the answer is enough to write the
# dict back to its exact bytes; when those are a media key, the text is put back.
_MEDIA_KEY = re.compile(r"AF1Qip[A-Za-z0-9_-]{20,}")


def _as_bytes(item, entry):
    """The exact bytes a decoded sub-message came from (re-encoded with its type and field order)."""
    from blackboxprotobuf import encode_message

    out = encode_message({"1": item}, {"1": entry})
    i = 1  # one tag byte for field 1, then the length as a varint
    while out[i] & 0x80:
        i += 1
    return out[i + 1 :]


def _fix_media_keys(value, typedef):
    """`value` with every media key that was decoded as a message turned back into its text."""
    if isinstance(value, list):
        return [_fix_media_keys(v, typedef) for v in value]
    if not isinstance(value, dict) or not isinstance(typedef, dict):
        return value
    out = {}
    for field, v in value.items():
        entry = typedef.get(field) or {}
        if entry.get("type") == "message":
            sub = entry.get("message_typedef") or {}

            def one(item, entry=entry, sub=sub):
                if isinstance(item, dict):
                    with contextlib.suppress(Exception):
                        text = _as_bytes(item, entry).decode("ascii")
                        if _MEDIA_KEY.fullmatch(text):
                            return text
                return _fix_media_keys(item, sub)

            v = [one(i) for i in v] if isinstance(v, list) else one(v)
        out[field] = v
    return out


def _read_media_keys_right():
    """Make gpmc's answers carry media keys as text (see above). Done once."""
    import gpmc.api

    real = gpmc.api.decode_message
    if getattr(real, "_gp_keys", False):
        return

    def decode(buf, *args, **kwargs):
        message, typedef = real(buf, *args, **kwargs)
        return _fix_media_keys(message, typedef), typedef

    decode._gp_keys = True
    gpmc.api.decode_message = decode


_read_media_keys_right()
