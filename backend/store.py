"""The app's two databases (state.db in SQLite, stats.db in Turso), its log and the shared runtime state."""

import collections
import sqlite3
import sys
import threading
import time

import cache
from config import DB_FILE, NET_HISTORY, STARTED, STATS_FILE

upload_lock = threading.Lock()


log_lines = collections.deque(maxlen=300)  # (unix time, kind, text, file name or None)
state = {
    "phase": "starting",
    "done": 0,
    "total": 0,
    "last_scan": 0,
    "error": "",
    "current": None,  # {"name", "bytes_done", "bytes_total", "step", "kind", "account"}
    "library": {"files": 0, "bytes": 0, "synced_files": 0, "synced_bytes": 0, "types": {}},
    "folders": {},  # top folder -> {"files", "bytes", "synced_files", "synced_bytes"}
    "pending": [],  # names waiting to upload (first 500)
    # Folder backup per account this round: {"phase": waiting|uploading|done|stopped, "done", "total",
    # "copies", "copies_done"}. Each account uploads on its own threads, side by side (run_round).
    "lanes": {},
    "index": [],  # every media file from the last scan: (rel path, is video, size, added, backed up)
    # Filled by scan and updated as copies finish, so the Folders page does not re-read the copies
    # table on every refresh. skip_copy: (path, extra account) that is not a folder copy (Snapchat
    # holds, and copies that gave up).
    "copied_ok": set(),
    "skip_copy": set(),
    # Of those: copies Google already had (nothing uploaded), and copies that gave up (failed).
    "copied_exists": set(),
    "copy_gave_up": set(),
    "session": {"started": STARTED, "uploaded_files": 0, "uploaded_bytes": 0},
    "login_failed": set(),  # accounts Google rejected; cleared on success or a new login
    "next_window": 0,
}
net = {
    "up": collections.deque(maxlen=NET_HISTORY),
    "down": collections.deque(maxlen=NET_HISTORY),
    "sent": 0,
    "received": 0,
}
wake = threading.Event()
background_work = threading.Event()  # new uploads: make their thumbnails soon
changed = threading.Condition()  # wakes live dashboards (/api/stream) when something happens
stream_slots = threading.BoundedSemaphore(16)
db_lock = threading.Lock()


def log(msg, kind="info", name=None):
    """Print, keep in memory for the live view, and save to the activity history."""
    now = time.time()
    out = sys.stderr if kind in ("error", "failed") else sys.stdout
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, file=out, flush=True)
    log_lines.append((now, kind, msg, name))
    save_event(now, kind, msg, name)
    notify_change()


changes = [0]  # bumped on every notify_change, so cached status answers refresh at once


def notify_change():
    changes[0] += 1
    with changed:
        changed.notify_all()


def db():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY, size INTEGER, mtime REAL, status TEXT,
            media_key TEXT, error TEXT, attempts INTEGER DEFAULT 0, updated REAL)"""
    )
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    if "account" not in cols:  # older installs: add the account column
        conn.execute("ALTER TABLE files ADD COLUMN account TEXT")
    if "sha1" not in cols:  # older installs: add the sha1 column (duplicate finder)
        conn.execute("ALTER TABLE files ADD COLUMN sha1 TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS files_sha1 ON files(sha1)")
    conn.execute("CREATE INDEX IF NOT EXISTS files_updated ON files(updated)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS albums (account TEXT, name TEXT, album_key TEXT, PRIMARY KEY (account, name))"
    )
    # Copies of a file in more Google accounts than the folder's first one (one row per account).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS copies (
            path TEXT NOT NULL, account TEXT NOT NULL, size INTEGER, mtime REAL, status TEXT,
            media_key TEXT, error TEXT, attempts INTEGER DEFAULT 0, updated REAL,
            PRIMARY KEY (path, account))"""
    )
    # Items moved out of Google storage (see "free up Google storage").
    conn.execute(
        """CREATE TABLE IF NOT EXISTS reclaim (
            account TEXT NOT NULL, media_key TEXT NOT NULL, dedup_key TEXT, name TEXT, kind TEXT,
            size INTEGER, quota INTEGER, taken REAL, favorite INTEGER, archived INTEGER, caption TEXT,
            state TEXT, error TEXT, local TEXT, new_key TEXT, checks INTEGER DEFAULT 0, updated REAL,
            PRIMARY KEY (account, media_key))"""
    )
    # Items copied from one Google account to another (see "copy between Google accounts").
    conn.execute(
        """CREATE TABLE IF NOT EXISTS copyjobs (
            src TEXT NOT NULL, dst TEXT NOT NULL, media_key TEXT NOT NULL, dedup_key TEXT, name TEXT,
            kind TEXT, size INTEGER, taken REAL, favorite INTEGER, archived INTEGER, caption TEXT,
            state TEXT, error TEXT, new_key TEXT, checks INTEGER DEFAULT 0, updated REAL,
            PRIMARY KEY (src, dst, media_key))"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS copyjobs_state ON copyjobs(state, taken)")
    # Free storage asks "how many of this account are queued / done / failed" many times a second.
    conn.execute("CREATE INDEX IF NOT EXISTS reclaim_state ON reclaim(account, state)")
    # Check first, then sync: an account added to a folder that is already backed up waits here
    # while its Google library is compared with the folder's files, then until the user starts it.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS prechecks (
            folder TEXT NOT NULL, account TEXT NOT NULL, state TEXT, total INTEGER DEFAULT 0,
            matched INTEGER DEFAULT 0, new INTEGER DEFAULT 0, new_bytes INTEGER DEFAULT 0,
            error TEXT DEFAULT '', added REAL, finished REAL, PRIMARY KEY (folder, account))"""
    )
    # SHA-1 of files not uploaded yet (uploaded ones keep theirs in files), for those comparisons.
    conn.execute("CREATE TABLE IF NOT EXISTS hashes (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sha1 TEXT)")
    # Files the user keeps here although they were deleted in Google Photos (see gone_items).
    conn.execute("CREATE TABLE IF NOT EXISTS gone_kept (path TEXT PRIMARY KEY, added REAL)")
    # Files deleted in Google Photos, per account (never uploaded there or anywhere again), and items
    # GP Sync removed in Google itself (never counted as deleted by the user).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS gone_seen (path TEXT NOT NULL, account TEXT NOT NULL, state TEXT, trash REAL,
            seen REAL, by_gp INTEGER DEFAULT 0, PRIMARY KEY (path, account))"""
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gone_removed (account TEXT NOT NULL, key TEXT NOT NULL, time REAL, "
        "PRIMARY KEY (account, key))"
    )
    # Keep in sync: everything `src` has is copied to `dst` every so often (both ways: two rows).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mirrors (
            src TEXT NOT NULL, dst TEXT NOT NULL, added REAL, last_run REAL, last_queued INTEGER DEFAULT 0,
            error TEXT DEFAULT '', PRIMARY KEY (src, dst))"""
    )
    have = {r[1] for r in conn.execute("PRAGMA table_info(copyjobs)")}
    for col in ("started", "finished"):  # when each copy began and ended (copy speed on the page)
        if col not in have:
            conn.execute(f"ALTER TABLE copyjobs ADD COLUMN {col} REAL")
    have = {r[1] for r in conn.execute("PRAGMA table_info(reclaim)")}
    for col, decl in (
        ("keep", "INTEGER DEFAULT 0"),  # keep the downloaded copy
        ("local_hash", "TEXT"),  # the downloaded file's dedup key, when Google served its edited copy
        ("started", "REAL"),  # when the download began (Freed page: how long it took)
        ("finished", "REAL"),  # when Google confirmed the free upload
        ("downloaded_at", "REAL"),  # when the download was checked (Time taken: where the time goes)
        ("uploaded_at", "REAL"),  # when the free upload finished
        ("use_copy", "INTEGER DEFAULT 0"),  # the user chose to free it with the copy Google serves
    ):
        if col not in have:
            conn.execute(f"ALTER TABLE reclaim ADD COLUMN {col} {decl}")
    # Copies kept on this server after freeing storage (Downloads page).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS downloads (
            id INTEGER PRIMARY KEY, account TEXT NOT NULL, name TEXT, kind TEXT, size INTEGER, taken REAL,
            path TEXT NOT NULL, media_key TEXT, added REAL)"""
    )
    # Snapchat memories (see "Snapchat memories"): one row per memory file, and fingerprints of
    # Google's thumbnails and of files here, so each is only made once.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS snap_items (
            path TEXT PRIMARY KEY, manifest TEXT, mid TEXT, kind TEXT, taken REAL, lat REAL, lon REAL,
            sha1 TEXT, orig_sha1 TEXT, width INTEGER, height INTEGER, poster TEXT, dhash TEXT,
            size INTEGER, mtime REAL, account TEXT, match TEXT, google_key TEXT, google_dedup TEXT,
            google_taken REAL, distance INTEGER, local TEXT, action TEXT, decided INTEGER DEFAULT 0,
            state TEXT, error TEXT, new_key TEXT, favorite INTEGER, archived INTEGER, caption TEXT,
            kept INTEGER DEFAULT 0, in_album INTEGER DEFAULT 0, original INTEGER DEFAULT 0, updated REAL)"""
    )
    # Every copy of a memory Google has (one is kept, or none; the others are deleted there).
    conn.execute(
        """CREATE TABLE IF NOT EXISTS snap_copies (
            path TEXT NOT NULL, media_key TEXT NOT NULL, dedup TEXT, taken REAL, how TEXT, distance INTEGER,
            original INTEGER DEFAULT 0, favorite INTEGER DEFAULT 0, local TEXT, state TEXT, error TEXT,
            PRIMARY KEY (path, media_key))"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS snap_prints (
            account TEXT NOT NULL, media_key TEXT NOT NULL, dhash TEXT, PRIMARY KEY (account, media_key))"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS snap_local (
            path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sha1 TEXT, dhash TEXT)"""
    )
    # iPhone Live Photos: the content identifier inside each still and short MOV ("" for none).
    conn.execute("CREATE TABLE IF NOT EXISTS live_ids (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, cid TEXT)")
    # Live Photos uploaded as two items (a still and a separate video) being replaced by one motion photo.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS live_fix (
            still TEXT NOT NULL, account TEXT NOT NULL, mov TEXT, state TEXT, old_still TEXT, old_mov TEXT,
            new_key TEXT, new_dedup TEXT, favorite INTEGER, archived INTEGER, caption TEXT, error TEXT,
            uploaded REAL, updated REAL, PRIMARY KEY (still, account))"""
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(live_fix)")}
    # fmt: 2 = the motion photo holds both originals (1.9.3 on); 1.9.0-1.9.2 made a JPEG + MP4 copy.
    # prev_motion: that older motion photo, replaced once the new one is confirmed.
    # dated: the date Google shows for the motion photo was checked (a photo with no date inside gets
    # the video's).
    for col in ("fmt INTEGER", "prev_motion TEXT", "kept TEXT", "dated INTEGER"):
        if col.split()[0] not in cols:
            conn.execute(f"ALTER TABLE live_fix ADD COLUMN {col}")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.commit()
    return conn


CONN = db()


def q(sql, args=()):
    with db_lock:
        cur = CONN.execute(sql, args)
        rows = cur.fetchall()  # before commit, so RETURNING rows are not lost
        if CONN.in_transaction:
            CONN.commit()
            cache.bump()  # cached answers that read the data are now stale
        return rows


def qmany(sql, rows):
    """One statement for many rows, in one transaction (one disk write instead of one per row)."""
    if not rows:
        return
    with db_lock:
        CONN.executemany(sql, rows)
        if CONN.in_transaction:
            CONN.commit()
            cache.bump()


def meta_get(k):
    rows = q("SELECT v FROM meta WHERE k=?", (k,))
    return rows[0][0] if rows else None


def meta_set(k, v):
    q("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))


STAT_COLUMNS = (
    "photos",
    "videos",
    "photo_bytes",
    "video_bytes",
    "existing",
    "failed",
    "net_sent",
    "net_received",
    "photo_ms",  # time spent uploading (added later; older rows have none)
    "video_ms",
)
HOURLY_SCHEMA = """CREATE TABLE IF NOT EXISTS hourly (
    hour INTEGER PRIMARY KEY,
    photos INTEGER NOT NULL DEFAULT 0, videos INTEGER NOT NULL DEFAULT 0,
    photo_bytes INTEGER NOT NULL DEFAULT 0, video_bytes INTEGER NOT NULL DEFAULT 0,
    existing INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
    net_sent INTEGER NOT NULL DEFAULT 0, net_received INTEGER NOT NULL DEFAULT 0,
    peak_up REAL NOT NULL DEFAULT 0, peak_down REAL NOT NULL DEFAULT 0)"""  # one row per hour (unix time // 3600)
STATS_SCHEMA = (
    HOURLY_SCHEMA,
    "CREATE TABLE IF NOT EXISTS events (time REAL NOT NULL, kind TEXT, text TEXT, name TEXT)",
    # One row per finished file: how long it took, for averages and insights.
    """CREATE TABLE IF NOT EXISTS uploads (time REAL NOT NULL, name TEXT, kind TEXT, bytes INTEGER,
       ms INTEGER, result TEXT, account TEXT)""",
    # Everything the app prints, so problems can be looked at later.
    "CREATE TABLE IF NOT EXISTS logs (time REAL NOT NULL, level TEXT, text TEXT)",
    # Per-minute averages of speed, CPU, memory and Google latency.
    """CREATE TABLE IF NOT EXISTS samples (minute INTEGER PRIMARY KEY, up REAL, down REAL, cpu REAL,
       mem INTEGER, latency REAL)""",
    # Dates: does the file keep its own capture date (inside: 1 yes, 0 no, NULL can't tell), the date
    # the user picked, the date sent to Google, and the "fix the date in Google" job for it.
    """CREATE TABLE IF NOT EXISTS media_dates (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sha1 TEXT,
       inside INTEGER, manual REAL, sent REAL, fix TEXT, error TEXT, favorite INTEGER, archived INTEGER,
       caption TEXT, updated REAL, previous_google REAL, previous_google_source TEXT)""",
    # Files without a date already added to the album for them (per account and album name).
    """CREATE TABLE IF NOT EXISTS undated_album (path TEXT NOT NULL, account TEXT NOT NULL, album TEXT,
       PRIMARY KEY (path, account))""",
    # Where each file came from (provenance.detect), the user's correction (decision: a source,
    # or NULL for the detected one), the estimated date of Snapchat saves, and what was done in
    # Google: album name it was added to, archived, caption written by GP Sync ("-" = it had its own).
    """CREATE TABLE IF NOT EXISTS provenance (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, source TEXT,
       app TEXT, device TEXT, app_version TEXT, os_version TEXT, taken REAL, confidence TEXT, reasons TEXT,
       est_date REAL, est_lo REAL, est_hi REAL, est_reason TEXT, decision TEXT, album TEXT,
       archived INTEGER, captioned TEXT, error TEXT, updated REAL)""",
)


stats_lock = threading.Lock()


def _dist_version(name):
    try:
        from importlib.metadata import version

        return version(name)
    except Exception:
        return ""


def open_stats():
    """Open the statistics database: Turso if possible, otherwise SQLite. Returns (connection, engine name)."""
    try:
        import turso  # optional at runtime, so a broken install can't stop the app

        conn = turso.connect(str(STATS_FILE))
        _create_stats_tables(conn)
        return conn, f"Turso {_dist_version('pyturso')}".strip()
    except Exception as e:
        print(f"Turso unavailable, using SQLite for statistics: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        conn = sqlite3.connect(STATS_FILE, check_same_thread=False)
        _create_stats_tables(conn)
        return conn, f"SQLite {sqlite3.sqlite_version} (Turso unavailable)"


def _create_stats_tables(conn):
    for sql in STATS_SCHEMA:
        conn.execute(sql)
    have = {row[1] for row in conn.execute("PRAGMA table_info(hourly)").fetchall()}
    for col in STAT_COLUMNS:
        if col not in have:  # columns added by newer versions
            conn.execute(f"ALTER TABLE hourly ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    date_cols = {row[1] for row in conn.execute("PRAGMA table_info(media_dates)").fetchall()}
    for col, kind in (("previous_google", "REAL"), ("previous_google_source", "TEXT")):
        if col not in date_cols:
            conn.execute(f"ALTER TABLE media_dates ADD COLUMN {col} {kind}")
    conn.commit()


STATS, STATS_ENGINE = open_stats()


def sq(sql, args=()):
    """Run one statement on the statistics database."""
    with stats_lock:
        cur = STATS.execute(sql, args)
        rows = cur.fetchall()
        STATS.commit()
        if sql.lstrip()[:6].upper() != "SELECT":
            cache.bump()
        return rows


def save_event(when, kind, text, name=None):
    """Store one activity entry. Never raises."""
    try:
        sq("INSERT INTO events (time, kind, text, name) VALUES (?,?,?,?)", (when, kind, text, name))
    except Exception as e:
        print(f"Could not save activity: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
