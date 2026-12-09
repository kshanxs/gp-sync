"""Google accounts: their saved logins, their order, and which folders each one backs up."""

import json
import os
import threading
import urllib.parse

import config
from config import ACCOUNTS_DIR, LEGACY_AUTH_FILE, MAX_ACCOUNTS, MEDIA
from settings import _as_list, get_settings, skipped, update_settings
from store import log, meta_get, meta_set, q, state, wake


def email_of(auth):
    params = urllib.parse.parse_qs(auth)
    return (params.get("Email") or params.get("email") or ["unknown"])[0]


def _account_file(email):
    safe = "".join(c for c in email if c.isalnum() or c in "@._-+")
    return ACCOUNTS_DIR / f"{safe}.auth"


def _account_paths():
    """{email: [auth files]} read from the files themselves: a file's name can differ from the
    email inside it (an older version, or a login whose email could not be read)."""
    found = {}
    for f in ACCOUNTS_DIR.glob("*.auth"):
        auth = f.read_text().strip()
        if auth:
            found.setdefault(email_of(auth), []).append(f)
    return found


def migrate_pace():
    """Once: files and items at once move to dynamic, the new default. The old defaults (3 and 4)
    were the most allowed then, so they say nothing about what the user wants now."""
    if meta_get("pace_dynamic"):
        return
    update_settings({"upload_workers": 0, "reclaim": {"workers": 0}})
    meta_set("pace_dynamic", "1")


def migrate_accounts():
    """Older installs: the single auth_data file becomes the first account."""
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    if LEGACY_AUTH_FILE.exists() and not any(ACCOUNTS_DIR.glob("*.auth")):
        auth = LEGACY_AUTH_FILE.read_text().strip()
        if auth:
            target = _account_file(email_of(auth))
            target.write_text(auth)
            target.chmod(0o600)
    first = accounts()
    if first and not _account_order():
        meta_set("account_order", json.dumps([e for e, _ in first]))
    if first:
        q("UPDATE files SET account=? WHERE account IS NULL", (first[0][0],))


def _account_order():
    try:
        return json.loads(meta_get("account_order") or "[]")
    except ValueError:
        return []


def accounts():
    """[(email, auth)] in the order they were added. The first one is the main account."""
    found = {}
    for f in ACCOUNTS_DIR.glob("*.auth"):
        auth = f.read_text().strip()
        if auth:
            found[email_of(auth)] = (auth, f.stat().st_mtime)
    order = _account_order()
    rank = {e: i for i, e in enumerate(order)}
    emails = sorted(found, key=lambda e: (rank.get(e, len(order)), found[e][1], e))
    return [(e, found[e][0]) for e in emails]


def parse_auth(auth):
    auth = (auth or "").strip()
    if "androidId=" not in auth:
        return None
    auth = auth[auth.index("androidId=") :].split()[0]
    return auth if "Email=" in auth else None


def save_account(auth):
    """Add or replace an account's login. Returns its email, or None if the text is not a login."""
    auth = parse_auth(auth)
    if not auth:
        return None
    email = email_of(auth)
    target = _account_file(email)
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    # The same login may be saved under another file name (older versions): replace it too, or the
    # stale login could still be the one that is used.
    others = [f for f in _account_paths().get(email, []) if f != target]
    existed = target.exists() or bool(others)
    if not existed and len(accounts()) >= MAX_ACCOUNTS:
        raise ValueError(f"Up to {MAX_ACCOUNTS} Google accounts can be connected. Remove one first.")
    target.write_text(auth)
    target.chmod(0o600)
    for f in others:
        f.unlink(missing_ok=True)
    order = _account_order()
    if email not in order:  # replacing a login keeps the account's place
        meta_set("account_order", json.dumps([*order, email]))
    state["login_failed"].discard(email)
    log(("Updated login for " if existed else "Connected Google account ") + email, "account")
    wake.set()
    return email


def remove_account(email):
    files = _account_paths().get(email) or [f for f in [_account_file(email)] if f.exists()]
    if files:
        for f in files:
            f.unlink(missing_ok=True)
        meta_set("account_order", json.dumps([e for e in _account_order() if e != email]))
        state["login_failed"].discard(email)  # no warning for an account that is gone
        q("DELETE FROM mirrors WHERE src=? OR dst=?", (email, email))  # nothing to keep in sync with
        with _clients_lock:
            _clients.pop(email, None)
        log(f"Removed Google account {email}", "account")
        return True
    return False


def folder_targets(st=None, tops=None):
    """Every account each top-level folder is backed up to; the first is its main account.

    An empty list means the folder is not backed up."""
    st = st or get_settings()
    accs = [a for a, _ in accounts()]
    tops = tops if tops is not None else list_top_folders()
    if st["folders"] is None:
        defaults = [t for t in tops if t in config.DEFAULT_FOLDERS] or tops
        return {t: (accs[:1] if t in defaults else []) for t in tops}
    out = {}
    for t in tops:
        chosen = [a for a in _as_list(st["folders"].get(t)) if a in accs]
        out[t] = list(dict.fromkeys(chosen))[:MAX_ACCOUNTS]
    return out


def folder_map(st=None, tops=None):
    """The main account of each top-level folder. "" means it is not backed up."""
    return {t: (accs[0] if accs else "") for t, accs in folder_targets(st, tops).items()}


def list_top_folders():
    try:
        return sorted(e.name for e in os.scandir(MEDIA) if e.is_dir() and not skipped(e.name))
    except OSError:
        return []


_clients = {}  # account -> (login, gpmc Client): one login per account, renewed by gpmc when due
_clients_lock = threading.Lock()
