"""Google Photos albums: which album a file goes in, and adding items to it."""

import base64
import collections
import json
import threading
import time

from config import rel
from google_library import _library_rows, outage_kind
from store import log, meta_get, q


def album_name(path, mode):
    """Album for a file: "top" = first folder below the top-level folder, "parent" = the file's own folder."""
    parts = rel(path).split("/")[:-1]
    if mode == "off" or not parts:
        return None
    if mode == "top":
        return parts[1] if len(parts) > 1 else parts[0]
    return parts[-1]


albums_lock = threading.Lock()  # uploads and the date worker both add to albums


_album_error = [None]  # the last error add_to_album saw (album_add looks at it)


def add_to_album(client, account, name, keys, quiet=False):
    """Add media to an album, creating it the first time (or again if it was deleted in Google
    Photos). Returns True if it worked. `quiet`: the caller reports failures."""
    _album_error[0] = None
    with albums_lock:
        row = q("SELECT album_key FROM albums WHERE account=? AND name=?", (account, name))
        try:
            try:
                if not row:
                    raise LookupError
                client.api.add_media_to_album(album_media_key=row[0][0], media_keys=keys)
            except Exception as e:  # no album yet, or it was deleted in Google Photos: make a new one
                if outage_kind(e):
                    raise
                key = client.api.create_album(album_name=name, media_keys=keys)
                q("INSERT OR REPLACE INTO albums VALUES (?,?,?)", (account, name, key))
            log(f"Added {len(keys)} item(s) to album {name}", "album")
            return True
        except Exception as e:
            _album_error[0] = e
            if not quiet:
                log(f"Could not update album {name}: {type(e).__name__}: {e}", "error")
            return False


_VISIBLE = "COALESCE(trash_timestamp, 0) = 0 AND COALESCE(is_locked, 0) = 0"
_album_refused = {}  # (account, media key) -> when Google refused it; tried again later
ALBUM_RETRY = 6 * 3600


def _usable_keys(account, items):
    """Check album items [(path, media key)] against the account's library list. A key Google no
    longer has (the item was replaced, by Free storage for example) is swapped for the item's
    current one, found by its fingerprint. Items gone from Google, or in its Trash or Locked folder,
    are left out once the list was read after their upload. Returns (items to add, paths left out)."""
    refreshed = float(meta_get(f"library_refreshed:{account}") or 0)
    if not refreshed:
        return items, []
    ok = set()
    keys = [k for _, k in items]
    for i in range(0, len(keys), 500):
        part = keys[i : i + 500]
        rows = _library_rows(
            account,
            f"SELECT media_key FROM remote_media WHERE media_key IN ({','.join('?' * len(part))}) AND {_VISIBLE}",
            part,
        )
        if rows is None:  # no list here yet
            return items, []
        ok |= {r[0] for r in rows}
    missing = [p for p, k in items if k not in ok]
    if not missing:
        return items, []
    info = {
        p: (sha, up)
        for p, sha, up in q(
            "SELECT path, sha1, updated FROM files WHERE path IN (SELECT value FROM json_each(?))",
            (json.dumps(missing),),
        )
    }
    dedup = {p: _b64_hash(bytes.fromhex(sha)) for p, (sha, _) in info.items() if sha}
    current = {}
    wanted = sorted(set(dedup.values()))
    for i in range(0, len(wanted), 500):
        part = wanted[i : i + 500]
        for d, k in (
            _library_rows(
                account,
                f"""SELECT dedup_key, media_key FROM remote_media WHERE dedup_key IN ({",".join("?" * len(part))})
                AND {_VISIBLE} ORDER BY is_canonical""",  # the main copy last, so it wins
                part,
            )
            or []
        ):
            current[d] = k
    out, gone = [], []
    for p, k in items:
        if k in ok:
            out.append((p, k))
        elif dedup.get(p) in current:
            new = current[dedup[p]]
            out.append((p, new))
            q("UPDATE files SET media_key=? WHERE path=? AND media_key=?", (new, p, k))
        elif refreshed > (info.get(p, (None, 0))[1] or 0):
            gone.append(p)
        else:
            out.append((p, k))  # uploaded after the list was read: try it as it is
    return out, gone


def album_add(client, account, name, items):
    """Add files [(path, media key)] to album `name`. One item Google can't find makes it refuse a
    whole batch, so a refused batch is split to find it, and the rest still goes in.
    Returns (paths added, paths left out, ok); ok is False when nothing could be added."""
    now = time.time()
    items = [(p, k) for p, k in items if now - _album_refused.get((account, k), 0) > ALBUM_RETRY]
    items, gone = _usable_keys(account, items)
    added, refused, calls = [], [], [0]

    def put(part):
        calls[0] += 1
        if add_to_album(client, account, name, [k for _, k in part], quiet=True):
            added.extend(part)
            return
        if outage_kind(_album_error[0]) or len(part) == 1 or calls[0] >= 24:
            refused.extend(part)
            return
        put(part[: len(part) // 2])
        put(part[len(part) // 2 :])

    if items:
        put(items)
    err = _album_error[0]
    if refused and (added or len(refused) < len(items)):
        for _, k in refused:
            _album_refused[(account, k)] = now
        _refresh_requests.append(account)  # read the library: their current keys are found then
        log(f"Album {name}: Google Photos couldn't find {len(refused)} item(s); trying them again later", "album")
    ok = bool(added) or not items
    if not ok and items and err is not None:
        log(f"Could not update album {name}: {type(err).__name__}: {err}", "error")
    return [p for p, _ in added], gone + [p for p, _ in refused], ok


def flush_albums(client, account, queued):
    """Add uploaded media to their albums, creating albums the first time."""
    for name, keys in list(queued.items()):
        if keys:
            add_to_album(client, account, name, keys)
        queued[name] = []


def _b64_hash(digest):
    """Google's dedup key: the file's SHA-1 in URL-safe base64."""
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


_refresh_requests = collections.deque()
