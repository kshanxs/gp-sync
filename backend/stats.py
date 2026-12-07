"""The activity history, app log and upload statistics kept in stats.db."""

import collections
import contextlib
import re
import sys
import time

import config
from store import STAT_COLUMNS, STATS, sq, state, stats_lock

EVENT_DAYS = 90  # activity history kept this long
LOG_DAYS = 30
SAMPLE_DAYS = 14


def init_events():
    """Indexes, and drop history older than it is kept."""
    now = time.time()
    for table, days in (("events", EVENT_DAYS), ("logs", LOG_DAYS), ("uploads", None)):
        sq(f"CREATE INDEX IF NOT EXISTS {table}_time ON {table}(time)")
        if days:
            sq(f"DELETE FROM {table} WHERE time < ?", (now - days * 86400,))
    sq("DELETE FROM samples WHERE minute < ?", (int(now // 60) - SAMPLE_DAYS * 1440,))
    # Date fixes and freed storage used to be saved as plain uploads.
    sq("UPDATE events SET kind='fixed' WHERE kind='uploaded' AND text LIKE 'Fixed the date of %'")
    sq("UPDATE events SET kind='freed' WHERE kind='uploaded' AND text LIKE 'Freed %'")
    sq("UPDATE events SET kind='deleted' WHERE kind='info' AND text LIKE 'Deleted % in Google Photos%'")
    sq("UPDATE events SET kind='downloaded' WHERE kind='info' AND text LIKE 'Downloaded % from Google%'")
    with contextlib.suppress(OSError):
        clean_chunks()


EVENT_KINDS = {
    "uploaded": ("uploaded",),
    # What GP Sync changed in Google Photos besides new uploads.
    "google": ("fixed", "freed", "copied", "deleted", "downloaded"),
    "exists": ("exists",),
    "failed": ("failed", "error"),
    "system": ("scan", "info", "pause", "resume", "account", "album", "received", "gone", "removed"),
}


def like(text):
    """`text` for a LIKE ... ESCAPE '\\' pattern, so % and _ match only themselves."""
    return str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _before(value):
    """A paging time from the dashboard, or None when it is missing or not a number."""
    try:
        return float(value) if value else None
    except (TypeError, ValueError):
        return None


def activity(kind="all", query="", before=None, limit=100):
    """Saved activity, newest first. `kind` is all, uploaded, google, exists, failed or system."""
    where, args = [], []
    if kind in EVENT_KINDS:
        where.append(f"kind IN ({', '.join('?' * len(EVENT_KINDS[kind]))})")
        args += EVENT_KINDS[kind]
    if query:
        where.append("text LIKE ? ESCAPE '\\'")
        args.append(f"%{like(query)}%")
    if (before := _before(before)) is not None:
        where.append("time < ?")
        args.append(before)
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    rows = sq(f"SELECT time, kind, text, name FROM events {sql_where} ORDER BY time DESC LIMIT ?", (*args, int(limit)))
    return {"items": [{"time": t, "kind": k, "text": x, "name": n} for t, k, x, n in rows]}


def save_upload(name, kind, size, ms, result, account):
    """Store how long one file took. Never raises."""
    try:
        sq(
            "INSERT INTO uploads (time, name, kind, bytes, ms, result, account) VALUES (?,?,?,?,?,?,?)",
            (time.time(), name, kind, int(size), int(ms), result, account),
        )
    except Exception as e:
        print(f"Could not save upload time: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def _per(total, count):
    return total / count if count else 0


def insights(tz_offset_min=0):
    """Averages and patterns: upload time, file sizes, busiest hours and days, file types."""
    t = totals()
    lib = state["library"]
    offset = int(tz_offset_min) * 60
    kinds = {}
    for kind, n, size, ms, slow in sq(
        """SELECT kind, COUNT(*), COALESCE(SUM(bytes), 0), COALESCE(SUM(ms), 0), COALESCE(MAX(ms), 0)
           FROM uploads WHERE result='uploaded' GROUP BY kind"""
    ):
        kinds[kind] = {"files": n, "bytes": size, "ms": ms, "max_ms": slow}
    hours = [0] * 24
    for h, n in sq(
        "SELECT CAST((time + ?) / 3600 AS INTEGER) % 24 AS h, COUNT(*) FROM uploads WHERE result='uploaded' GROUP BY h",
        (offset,),
    ):
        hours[int(h)] = n
    weekdays = [0] * 7  # Monday first
    for d, n in sq(
        """SELECT (CAST((time + ?) / 86400 AS INTEGER) + 3) % 7 AS d, COUNT(*)
           FROM uploads WHERE result='uploaded' GROUP BY d""",
        (offset,),
    ):
        weekdays[int(d)] = n

    def rows(sql):
        return [{"time": tm, "name": n, "kind": k, "bytes": b, "ms": ms} for tm, n, k, b, ms in sq(sql)]

    total_ms = t["photo_ms"] + t["video_ms"]
    uploaded = t["photos"] + t["videos"]
    timed = sum(k["files"] for k in kinds.values())
    timed_bytes = sum(k["bytes"] for k in kinds.values())
    timed_ms = sum(k["ms"] for k in kinds.values())
    return {
        "upload_ms": total_ms,
        "uploaded": uploaded,
        "timed_files": timed,  # files with a recorded upload time
        "avg_ms": _per(timed_ms, timed),
        "avg_speed": _per(timed_bytes, timed_ms / 1000),  # bytes per second while uploading
        "photo": {
            "avg_ms": _per(kinds.get("photo", {}).get("ms", 0), kinds.get("photo", {}).get("files", 0)),
            "max_ms": kinds.get("photo", {}).get("max_ms", 0),
            "avg_bytes": _per(lib.get("photo_bytes", 0), lib.get("photos", 0)),
            "avg_uploaded_bytes": _per(t["photo_bytes"], t["photos"]),
            "files": lib.get("photos", 0),
            "bytes": lib.get("photo_bytes", 0),
        },
        "video": {
            "avg_ms": _per(kinds.get("video", {}).get("ms", 0), kinds.get("video", {}).get("files", 0)),
            "max_ms": kinds.get("video", {}).get("max_ms", 0),
            "avg_bytes": _per(lib.get("video_bytes", 0), lib.get("videos", 0)),
            "avg_uploaded_bytes": _per(t["video_bytes"], t["videos"]),
            "files": lib.get("videos", 0),
            "bytes": lib.get("video_bytes", 0),
        },
        "types": sorted(
            ({"ext": e, "files": n, "bytes": b} for e, (n, b) in lib.get("types", {}).items()),
            key=lambda x: -x["bytes"],
        ),
        "by_hour": hours,
        "by_weekday": weekdays,
        "largest": rows(
            "SELECT time, name, kind, bytes, ms FROM uploads WHERE result='uploaded' ORDER BY bytes DESC LIMIT 5"
        ),
        "slowest": rows(
            "SELECT time, name, kind, bytes, ms FROM uploads WHERE result='uploaded' ORDER BY ms DESC LIMIT 5"
        ),
        "tz_offset_min": int(tz_offset_min),
    }


class LogTee:
    """Copies printed lines to the logs table, a few at a time from a background thread."""

    def __init__(self, stream, level):
        self.stream, self.level = stream, level
        self.buf = ""

    def write(self, text):
        self.stream.write(text)
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = LOG_STAMP.sub("", line, count=1).rstrip()  # the time is stored separately
            if line.strip():
                level = "warning" if line.startswith("WARNING ") else self.level
                pending_logs.append((time.time(), level, line[:2000]))
        return len(text)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


pending_logs = collections.deque(maxlen=5000)
LOG_STAMP = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ")


def flush_logs():
    rows = []
    while pending_logs:
        rows.append(pending_logs.popleft())
    if not rows:
        return
    try:
        with stats_lock:
            for row in rows:
                STATS.execute("INSERT INTO logs (time, level, text) VALUES (?,?,?)", row)
            STATS.commit()
    except Exception as e:
        sys.__stdout__.write(f"Could not save the log: {type(e).__name__}: {e}\n")  # not to the log: no loop


def log_writer():
    while True:
        time.sleep(2)
        flush_logs()


def app_logs(level="all", query="", before=None, limit=200):
    where, args = [], []
    if level == "info":
        where.append("level = 'info'")
    elif level == "error":  # problems: errors and warnings
        where.append("level IN ('error', 'warning')")
    if query:
        where.append("text LIKE ? ESCAPE '\\'")
        args.append(f"%{like(query)}%")
    if (before := _before(before)) is not None:
        where.append("time < ?")
        args.append(before)
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""
    rows = sq(f"SELECT time, level, text FROM logs {sql_where} ORDER BY time DESC LIMIT ?", (*args, int(limit)))
    return {"items": [{"time": t, "level": lv, "text": x} for t, lv, x in rows]}


def totals():
    sums = ", ".join(f"COALESCE(SUM({c}), 0)" for c in STAT_COLUMNS)
    row = sq(f"SELECT {sums}, COALESCE(MAX(peak_up), 0), COALESCE(MIN(hour), 0) FROM hourly")[0]
    return {**dict(zip((*STAT_COLUMNS, "peak_up"), row[:-1], strict=True)), "since": row[-1] * 3600}


CHUNKS = ".chunks"  # unfinished resumable uploads (a dot folder, so never scanned)


def clean_chunks(max_age=2 * 86400):
    d = config.UPLOAD_DIR / CHUNKS
    if d.is_dir():
        for f in d.glob("*.part"):
            if time.time() - f.stat().st_mtime > max_age:
                f.unlink(missing_ok=True)
