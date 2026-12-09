"""Per-minute metrics, network speed, CPU, memory and Google latency, and the daily totals built from them."""

import collections
import os
import socket
import sys
import threading
import time
from pathlib import Path

from config import NET_HISTORY, VIDEO_EXTS, ext, rel
from stats import SAMPLE_DAYS, init_events
from store import CONN, STAT_COLUMNS, STATS, db_lock, meta_get, meta_set, net, q, sq, state, stats_lock


def save_minute(minute, up, down, cpu, mem, ms):
    try:
        sq(
            "INSERT OR REPLACE INTO samples (minute, up, down, cpu, mem, latency) VALUES (?,?,?,?,?,?)",
            (int(minute), up, down, cpu, int(mem), ms),
        )
    except Exception as e:
        print(f"Could not save metrics: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def minute_sampler():
    """Every minute: store averages from the live samplers. Once a day: drop old history."""
    last_prune = time.time()
    while True:
        time.sleep(60 - time.time() % 60 + 0.5)
        now = time.time()

        def avg(d, n=60):
            vals = list(d)[-n:]
            return sum(vals) / len(vals) if vals else 0

        recent = [ms for t, ms in latency if ms is not None and now - t < 90]
        save_minute(
            now // 60 - 1,
            avg(net["up"]),
            avg(net["down"]),
            avg(res["cpu"]),
            avg(res["mem"]),
            sum(recent) / len(recent) if recent else None,
        )
        if now - last_prune > 86400:
            init_events()
            last_prune = now


def metrics(hours=24):
    """Per-minute history grouped so about 240 points come back."""
    hours = max(1, min(int(hours), SAMPLE_DAYS * 24))
    step = max(1, hours * 60 // 240)  # minutes per point
    first = int(time.time() // 60) - hours * 60
    rows = sq(
        """SELECT minute / ? * ? AS m, AVG(up), MAX(up), AVG(down), MAX(down), AVG(cpu), AVG(mem), AVG(latency)
           FROM samples WHERE minute >= ? GROUP BY m ORDER BY m""",
        (step, step, first),
    )
    keys = ("up", "up_max", "down", "down_max", "cpu", "mem", "latency")
    return {
        "hours": hours,
        "step_min": step,
        "points": [{"time": m * 60, **dict(zip(keys, vals, strict=True))} for m, *vals in rows],
    }


def migrate_stats():
    """Move statistics kept in state.db by version 1.0.3 into the Turso database."""
    with db_lock:
        has_old = CONN.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hourly'").fetchone()
        rows = CONN.execute("SELECT * FROM hourly").fetchall() if has_old else []
    if not has_old:
        return
    cols = ", ".join(("hour", *STAT_COLUMNS, "peak_up", "peak_down"))
    with stats_lock:
        for row in rows:
            STATS.execute(f"INSERT OR REPLACE INTO hourly ({cols}) VALUES ({', '.join('?' * len(row))})", row)
        STATS.commit()
    with db_lock:
        CONN.execute("DROP TABLE hourly")
        CONN.commit()


def add_stats(when=None, peak_up=0.0, peak_down=0.0, **counts):
    """Add counts to the hour containing `when` (default now) and raise its peak speeds.

    Never raises: statistics must not interrupt uploads."""
    try:
        _add_stats(when, peak_up, peak_down, **counts)
    except Exception as e:
        print(f"Could not save statistics: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def _add_stats(when, peak_up, peak_down, **counts):
    hour = int((when or time.time()) // 3600)
    cols = [c for c in counts if c in STAT_COLUMNS]
    sq(
        f"""INSERT INTO hourly (hour, {", ".join([*cols, "peak_up", "peak_down"])})
            VALUES (?{", ?" * (len(cols) + 2)})
            ON CONFLICT(hour) DO UPDATE SET {"".join(f"{c}={c}+excluded.{c}, " for c in cols)}
            peak_up=MAX(peak_up, excluded.peak_up), peak_down=MAX(peak_down, excluded.peak_down)""",
        (hour, *(int(counts[c]) for c in cols), peak_up, peak_down),
    )


def backfill_stats():
    """Once: build daily history from uploads made before statistics existed."""
    if meta_get("stats_backfilled"):
        return
    rows = q("SELECT path, size, status, updated FROM files WHERE status IN ('uploaded','exists') AND updated")
    for path, size, status, updated in rows:
        if status == "exists":
            add_stats(updated, existing=1)
        elif ext(path) in VIDEO_EXTS:
            add_stats(updated, videos=1, video_bytes=size)
        else:
            add_stats(updated, photos=1, photo_bytes=size)
    meta_set("stats_backfilled", "1")


def history(days=365, tz_offset_min=0):
    """Daily totals for the last `days` days, in the viewer's time zone (offset east of UTC, minutes)."""
    offset = int(tz_offset_min) * 60
    today = int((time.time() + offset) // 86400)
    first = today - int(days) + 1
    sums = ", ".join(f"SUM({c})" for c in STAT_COLUMNS)
    rows = sq(
        f"""SELECT (hour * 3600 + ?) / 86400 AS d, {sums}, MAX(peak_up), MAX(peak_down)
            FROM hourly WHERE hour * 3600 + ? >= ? * 86400 GROUP BY d ORDER BY d""",
        (offset, offset, first),
    )
    out = []
    for d, *vals in rows:
        day = time.strftime("%Y-%m-%d", time.gmtime(d * 86400))
        out.append({"day": day, **dict(zip((*STAT_COLUMNS, "peak_up", "peak_down"), vals, strict=True))})
    return {
        "days": int(days),
        "tz_offset_min": int(tz_offset_min),
        "first": time.strftime("%Y-%m-%d", time.gmtime(first * 86400)),
        "today": time.strftime("%Y-%m-%d", time.gmtime(today * 86400)),
        "data": out,
    }


PROCESSES = ("uploads", "freed", "copied", "fixed", "snapchat")


def process_activity(days=371, tz_offset_min=0):
    """Each process's own history, in the viewer's time zone: items and bytes per day, and when in
    the day and week they happen. Uploads come from the hourly statistics and the uploads list;
    freed storage, copies and date fixes from their own records."""
    offset = int(tz_offset_min) * 60
    since = time.time() - int(days) * 86400

    def blank():
        return {"days": {}, "hours": [0] * 24, "weekdays": [0] * 7, "count": 0, "bytes": 0}

    out = {p: blank() for p in PROCESSES}

    def add(proc, when, size=0, n=1, hour_too=True):
        if not when:
            return
        local = when + offset
        day = time.strftime("%Y-%m-%d", time.gmtime(local))
        d = out[proc]["days"].setdefault(day, {"day": day, "count": 0, "bytes": 0})
        d["count"] += n
        d["bytes"] += size or 0
        out[proc]["count"] += n
        out[proc]["bytes"] += size or 0
        if hour_too:
            out[proc]["hours"][int(local // 3600) % 24] += n
            out[proc]["weekdays"][(int(local // 86400) + 3) % 7] += n  # Monday first (1970-01-01 was a Thursday)

    # Uploads: daily totals from the hourly statistics, hours and weekdays from each finished file.
    for hour, n, b in sq(
        """SELECT hour, photos + videos, photo_bytes + video_bytes FROM hourly
           WHERE hour * 3600 >= ? AND photos + videos > 0""",
        (since,),
    ):
        add("uploads", hour * 3600, b, n, hour_too=False)
    for (when,) in sq("SELECT time FROM uploads WHERE time >= ? AND result = 'uploaded'", (since,)):
        local = when + offset
        out["uploads"]["hours"][int(local // 3600) % 24] += 1
        out["uploads"]["weekdays"][(int(local // 86400) + 3) % 7] += 1
    for when, size in q(
        """SELECT COALESCE(finished, updated), quota FROM reclaim
           WHERE state = 'done' AND COALESCE(finished, updated) >= ?""",
        (since,),
    ):
        add("freed", when, size)
    for when, size in q(
        """SELECT COALESCE(finished, updated), size FROM copyjobs WHERE state IN ('copied', 'done')
           AND COALESCE(finished, updated) >= ?""",
        (since,),
    ):
        add("copied", when, size)
    for (when,) in sq("SELECT time FROM events WHERE kind = 'fixed' AND time >= ?", (since,)):
        add("fixed", when)
    # Snapchat memories finished (added to the album, replaced or uploaded).
    for when, size in q("SELECT updated, size FROM snap_items WHERE state = 'done' AND updated >= ?", (since,)):
        add("snapchat", when, size)
    for proc in out.values():
        proc["days"] = sorted(proc["days"].values(), key=lambda d: d["day"])
    today = int((time.time() + offset) // 86400)
    return {
        "today": time.strftime("%Y-%m-%d", time.gmtime(today * 86400)),
        "tz_offset_min": int(tz_offset_min),
        "processes": out,
        "uploaded": uploads_by_kind(since, offset),
    }


UPLOAD_KINDS = ("backup", "freed", "copied", "snapchat")


def uploads_by_kind(since, offset=0):
    """Every file sent to Google, per day and by what sent it: the backup of your folders, Free
    storage (each item goes up again the free way), copies to another account, and Snapchat
    memories. {kind: {"days": [{day, count, bytes}], "count", "bytes"}}."""
    out = {k: {"days": {}, "count": 0, "bytes": 0} for k in UPLOAD_KINDS}

    def add(kind, when, size):
        if not when:
            return
        day = time.strftime("%Y-%m-%d", time.gmtime(when + offset))
        d = out[kind]["days"].setdefault(day, {"day": day, "count": 0, "bytes": 0})
        d["count"] += 1
        d["bytes"] += size or 0
        out[kind]["count"] += 1
        out[kind]["bytes"] += size or 0

    # The backup and Snapchat both record each upload; a memory's file says which one sent it.
    snaps = {rel(p) for (p,) in q("SELECT path FROM snap_items")}
    for when, name, size in sq(
        "SELECT time, name, bytes FROM uploads WHERE time >= ? AND result = 'uploaded'", (since,)
    ):
        add("snapchat" if name in snaps else "backup", when, size)
    for when, size in q("SELECT uploaded_at, size FROM reclaim WHERE uploaded_at >= ?", (since,)):
        add("freed", when, size)
    for when, size in q(
        """SELECT COALESCE(finished, updated), size FROM copyjobs WHERE state IN ('copied', 'done')
           AND COALESCE(finished, updated) >= ?""",
        (since,),
    ):
        add("copied", when, size)
    for kind in out.values():
        kind["days"] = sorted(kind["days"].values(), key=lambda d: d["day"])
    return out


def read_net_counters():
    """Total bytes received and sent on this container's network (all but loopback)."""
    rx = tx = 0
    try:
        with open("/proc/net/dev") as f:
            for line in f.readlines()[2:]:
                name, data = line.split(":", 1)
                if name.strip() == "lo":
                    continue
                fields = data.split()
                rx += int(fields[0])
                tx += int(fields[8])
    except OSError:
        pass
    return rx, tx


# Nobody is watching and nothing is uploading: sample less often to save CPU.
IDLE_STEP = 5
viewers = {"streams": 0, "last_request": 0.0}
watched_event = threading.Event()  # set when a dashboard shows up, so samplers speed up at once


def watched():
    """True while a dashboard is open (a live stream or a request in the last 20 s)."""
    return viewers["streams"] > 0 or time.time() - viewers["last_request"] < 20


def saw_viewer():
    was = watched()
    viewers["last_request"] = time.time()
    if not was:
        watched_event.set()


def sample_step():
    return 1 if watched() or state["phase"] in ("uploading", "scanning") else IDLE_STEP


def pause_for(seconds):
    """Sleep, but wake early when a dashboard opens."""
    if watched_event.wait(seconds):
        watched_event.clear()


def _repeat(d, value, n):
    for _ in range(n):
        d.append(value)


def sampler():
    """Network speed, CPU, memory and disk: every second while watched or busy, else every 5 s.

    Slow samples are repeated so each chart point still stands for one second."""
    prev_rx, prev_tx = read_net_counters()
    prev_cpu, prev_io = read_cpu_seconds(), read_io()
    prev_t = last_flush = time.time()
    pending = {"net_sent": 0, "net_received": 0, "peak_up": 0.0, "peak_down": 0.0}
    while True:
        pause_for(sample_step())
        rx, tx = read_net_counters()
        cpu, io = read_cpu_seconds(), read_io()
        now = time.time()
        dt = max(now - prev_t, 0.001)
        n = max(1, min(round(dt), NET_HISTORY))
        got, sent = max(rx - prev_rx, 0), max(tx - prev_tx, 0)
        _repeat(net["down"], got / dt, n)
        _repeat(net["up"], sent / dt, n)
        net["received"] += got
        net["sent"] += sent
        pending["net_received"] += got
        pending["net_sent"] += sent
        pending["peak_up"] = max(pending["peak_up"], sent / dt)
        pending["peak_down"] = max(pending["peak_down"], got / dt)
        used, limit = read_memory()
        _repeat(res["cpu"], max(cpu - prev_cpu, 0) / dt * 100, n)
        _repeat(res["mem"], used, n)
        _repeat(res["read"], max(io[0] - prev_io[0], 0) / dt, n)
        _repeat(res["write"], max(io[1] - prev_io[1], 0) / dt, n)
        res["mem_limit"] = limit
        prev_rx, prev_tx, prev_cpu, prev_io, prev_t = rx, tx, cpu, io, now
        # Write once a minute, and when the hour changes so traffic lands in the right hour.
        if now - last_flush >= 60 or int(now // 3600) != int(last_flush // 3600):
            add_stats(last_flush if int(now // 3600) != int(last_flush // 3600) else now, **pending)
            pending = dict.fromkeys(pending, 0)
            last_flush = now


res = {
    "cpu": collections.deque(maxlen=NET_HISTORY),  # percent of one core
    "mem": collections.deque(maxlen=NET_HISTORY),  # bytes
    "read": collections.deque(maxlen=NET_HISTORY),  # disk bytes per second
    "write": collections.deque(maxlen=NET_HISTORY),
    "mem_limit": 0,
    "cores": os.cpu_count() or 1,
}
latency = collections.deque(maxlen=120)  # (unix time, milliseconds or None) every 30 s
LATENCY_HOST = ("photos.googleapis.com", 443)
CGROUP = Path("/sys/fs/cgroup")


def _read(path):
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def read_cpu_seconds():
    """CPU time used by this container (cgroup v2), or by this process."""
    for line in _read(CGROUP / "cpu.stat").splitlines():
        if line.startswith("usage_usec "):
            return int(line.split()[1]) / 1e6
    fields = _read("/proc/self/stat").rsplit(")", 1)[-1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK") if len(fields) > 12 else 0.0


def read_memory():
    """(bytes used, limit in bytes) for this container, or for this process and the machine."""
    used = _read(CGROUP / "memory.current").strip()
    limit = _read(CGROUP / "memory.max").strip()
    if used.isdigit():
        # Like `docker stats`: leave out file cache the kernel can drop at any time.
        for line in _read(CGROUP / "memory.stat").splitlines():
            if line.startswith("inactive_file "):
                used = str(max(0, int(used) - int(line.split()[1])))
                break
    total = 0
    for line in _read("/proc/meminfo").splitlines():
        if line.startswith("MemTotal:"):
            total = int(line.split()[1]) * 1024
    if not used.isdigit():
        for line in _read("/proc/self/status").splitlines():
            if line.startswith("VmRSS:"):
                used = str(int(line.split()[1]) * 1024)
    return int(used or 0), int(limit) if limit.isdigit() else total


def read_io():
    """Total bytes read and written to disk by this container (or process)."""
    rd = wr = 0
    stat = _read(CGROUP / "io.stat")
    if stat:
        for line in stat.splitlines():
            for part in line.split()[1:]:
                k, _, v = part.partition("=")
                if k == "rbytes":
                    rd += int(v)
                elif k == "wbytes":
                    wr += int(v)
        return rd, wr
    for line in _read("/proc/self/io").splitlines():
        k, _, v = line.partition(":")
        if k == "read_bytes":
            rd = int(v)
        elif k == "write_bytes":
            wr = int(v)
    return rd, wr


def measure_latency(host=LATENCY_HOST, timeout=5):
    """Milliseconds to open a connection to Google Photos (DNS + TCP), or None if it fails."""
    start = time.perf_counter()
    try:
        with socket.create_connection(host, timeout=timeout):
            return (time.perf_counter() - start) * 1000
    except OSError:
        return None


def latency_sampler():
    """Every 30 s while a dashboard is open or uploads run, every 5 min otherwise."""
    while True:
        latency.append((time.time(), measure_latency()))
        busy = watched() or state["phase"] == "uploading"
        deadline = time.time() + (30 if busy else 300)
        while time.time() < deadline:
            pause_for(max(1, deadline - time.time()))
            if watched() and deadline - time.time() > 30:
                break  # a dashboard just opened: measure now


def resources_json():
    def last(d):
        return d[-1] if d else 0

    ok = [ms for _, ms in latency if ms is not None]
    return {
        # Rounded: the live view sends this every couple of seconds, so it should be small.
        "cpu": [round(v, 1) for v in res["cpu"]],
        "mem": [int(v) for v in res["mem"]],
        "read": [int(v) for v in res["read"]],
        "write": [int(v) for v in res["write"]],
        "cpu_now": round(last(res["cpu"]), 1),
        "mem_now": int(last(res["mem"])),
        "read_now": int(last(res["read"])),
        "write_now": int(last(res["write"])),
        "mem_limit": res["mem_limit"],
        "cores": res["cores"],
        "latency": [{"time": int(t), "ms": None if ms is None else round(ms, 1)} for t, ms in latency],
        "latency_now": latency[-1][1] if latency else None,
        "latency_avg": sum(ok) / len(ok) if ok else None,
    }
