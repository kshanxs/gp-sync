"""The upload schedule (hours uploads may run) and the speed limit."""

import time

from settings import get_settings


def local_hour(st, now=None):
    return int(((now or time.time()) + st["tz_offset_min"] * 60) // 3600) % 24


def upload_allowed(st=None, now=None):
    """True when the schedule lets uploads run now."""
    st = st or get_settings()
    s = st["schedule"]
    if not s["enabled"] or s["start"] == s["end"]:
        return True
    h = local_hour(st, now)
    return s["start"] <= h < s["end"] if s["start"] < s["end"] else (h >= s["start"] or h < s["end"])


def next_window(st=None, now=None):
    """Unix time when the upload window next opens (now if it is open)."""
    st = st or get_settings()
    now = now or time.time()
    if upload_allowed(st, now):
        return now
    # Local hours start on the hour in the viewer's time zone, which is not a UTC hour in zones
    # such as India (+05:30) or Nepal (+05:45).
    offset = int(st["tz_offset_min"]) * 60
    t = ((int(now) + offset) // 3600 + 1) * 3600 - offset
    for _ in range(25):
        if upload_allowed(st, t):
            return t
        t += 3600
    return now


class Throttle:
    """Sleeps inside gpmc's progress callback so the upload stays under the speed limit.

    `mbps`: a number, or a function returning this file's share now (it changes when another
    account starts or stops uploading, so the accounts together stay under the one limit)."""

    def __init__(self, mbps):
        self.mbps = mbps if callable(mbps) else (lambda: mbps)
        self.due = None  # when the bytes sent so far may have finished at the allowed rate
        self.sent = 0
        self.share = 0.0
        self.share_at = 0.0  # last time the share was read; progress calls reuse it for a quarter second

    def __call__(self, bytes_done):
        # Progress fires per chunk. Reading the lane count that often, on every file, is pure overhead.
        # No limit: don't read the clock (callers that fake time hand out one tick per read).
        now = None
        if self.share_at == 0.0 or (now := time.monotonic()) - self.share_at >= 0.25:
            self.share = self.mbps()
            if not self.share:
                self.due = None
                self.sent = bytes_done
                return
            if now is None:
                now = time.monotonic()
            self.share_at = now
        mbps = self.share
        rate = mbps * 1e6 / 8 if mbps else 0  # bytes per second
        if now is None:
            now = time.monotonic()
        if self.due is None:
            self.due = now
            self.sent = bytes_done
            return
        self.due += max(0, bytes_done - self.sent) / rate
        self.sent = bytes_done
        ahead = self.due - now
        if ahead > 0:
            time.sleep(min(ahead, 2.0))
        elif ahead < -2:
            self.due = now - 2  # a slow spell doesn't buy a long burst later
