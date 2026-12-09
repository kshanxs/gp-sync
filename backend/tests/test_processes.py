"""Each process (uploads, freed storage, copies, date fixes) keeps its own history."""

import time

import config
import metrics
import phone_uploads
import store


def test_each_process_has_its_own_days_hours_and_weekdays(clean_stats):
    store.q("DELETE FROM reclaim")
    store.q("DELETE FROM copyjobs")
    store.sq("DELETE FROM events")
    store.sq("DELETE FROM uploads")
    now = time.time()
    metrics.add_stats(now, photos=2, photo_bytes=300)
    store.sq("INSERT INTO uploads (time, name, kind, bytes, ms, result, account) VALUES (?,?,?,?,?,?,?)",
            (now, "a.jpg", "photo", 300, 10, "uploaded", "a"))  # fmt: skip
    store.q("""INSERT INTO reclaim (account, media_key, state, quota, finished, updated)
              VALUES ('a', 'K', 'done', 500, ?, ?)""", (now, now))  # fmt: skip
    store.q("""INSERT INTO copyjobs (src, dst, media_key, state, size, finished, updated)
              VALUES ('a', 'b', 'C', 'done', 70, ?, ?)""", (now - 86400, now - 86400))  # fmt: skip
    store.sq("INSERT INTO events (time, kind, text, name) VALUES (?, 'fixed', 'Fixed the date of x', 'x')", (now,))
    p = metrics.process_activity(30, 0)["processes"]
    assert p["uploads"]["count"] == 2 and p["uploads"]["bytes"] == 300 and sum(p["uploads"]["hours"]) == 1
    assert p["freed"]["count"] == 1 and p["freed"]["bytes"] == 500 and sum(p["freed"]["weekdays"]) == 1
    assert p["copied"]["days"][0]["count"] == 1 and p["copied"]["bytes"] == 70
    assert p["fixed"]["count"] == 1
    hour = int(now // 3600) % 24
    assert p["freed"]["hours"][hour] == 1


def test_backend_has_its_own_version():
    assert config.BACKEND_VERSION and phone_uploads.about()["backend_version"] == config.BACKEND_VERSION


def test_every_upload_counts_with_what_sent_it(clean_stats):
    """Uploads are counted from everything that sends files to Google: the backup, Free storage
    (the free re-upload), copies and Snapchat memories, each once."""
    store.q("DELETE FROM reclaim")
    store.q("DELETE FROM copyjobs")
    store.q("DELETE FROM snap_items")
    store.sq("DELETE FROM uploads")
    now = time.time()
    add = "INSERT INTO uploads (time, name, kind, bytes, ms, result, account) VALUES (?,?,?,?,?,?,?)"
    store.sq(add, (now, "Photos/a.jpg", "photo", 300, 10, "uploaded", "a"))
    store.sq(add, (now, "Photos/b.jpg", "photo", 300, 10, "failed", "a"))  # not sent
    store.sq(add, (now, "Photos/Snapchat/m.mp4", "video", 900, 10, "uploaded", "a"))
    store.q("INSERT INTO snap_items (path, manifest, mid, kind) VALUES (?, 'x', 'm', 'video')",
           (str(config.MEDIA / "Photos/Snapchat/m.mp4"),))  # fmt: skip
    store.q("""INSERT INTO reclaim (account, media_key, state, size, quota, uploaded_at)
              VALUES ('a', 'K', 'checking', 500, 500, ?)""", (now,))  # fmt: skip
    store.q("""INSERT INTO reclaim (account, media_key, state, size, quota)
              VALUES ('a', 'Q', 'queued', 800, 800)""")  # fmt: skip
    store.q("""INSERT INTO copyjobs (src, dst, media_key, state, size, finished, updated)
              VALUES ('a', 'b', 'C', 'copied', 70, ?, ?)""", (now, now))  # fmt: skip
    u = metrics.process_activity(30, 0)["uploaded"]
    assert {k: (v["count"], v["bytes"]) for k, v in u.items()} == {
        "backup": (1, 300),
        "freed": (1, 500),
        "copied": (1, 70),
        "snapchat": (1, 900),
    }
    assert u["freed"]["days"][0]["count"] == 1
