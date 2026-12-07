"""Cache (Redis or memory), lighter idle work, scan-now while paused,
HEAD requests, thumbnails made ahead of time and the installable app."""

import json
import urllib.error
import urllib.request

import pytest
from helpers import post

import cache
import config
import media_files
import metrics
import store
import sync
import uploader


def get(server, path, method="GET"):
    req = urllib.request.Request(server + path, method=method)
    with urllib.request.urlopen(req) as r:
        return r.status, dict(r.headers), r.read()


# --- cache


def test_memory_cache_and_generation():
    cache.clear()
    calls = []

    def make():
        calls.append(1)
        return b"answer"

    assert cache.remember("k", 60, make) == b"answer"
    assert cache.remember("k", 60, make) == b"answer"
    assert len(calls) == 1  # second answer came from the cache
    cache.bump()
    cache.remember("k", 60, make)
    assert len(calls) == 2  # data changed: made again


def test_database_writes_make_cached_answers_stale(media):
    gen = cache.generation()
    store.q("SELECT COUNT(*) FROM files")
    assert cache.generation() == gen  # reads keep the cache
    store.q("UPDATE files SET attempts=0 WHERE 0")
    assert cache.generation() > gen


def test_unreachable_redis_falls_back_to_memory(monkeypatch):
    monkeypatch.setattr(cache, "URL", "redis://127.0.0.1:1/0")  # nothing listens on port 1
    monkeypatch.setattr(cache, "_client", None)
    monkeypatch.setattr(cache, "_down_until", 0.0)
    cache.set("x", b"1", 60)
    assert cache.get("x") == b"1"
    assert cache.info()["backend"] == "memory (Redis unreachable)"


def test_memory_cache_stays_bounded(monkeypatch):
    cache.clear()
    monkeypatch.setattr(cache, "MEMORY_LIMIT", 1000)
    for i in range(50):
        cache.set(f"k{i}", b"x" * 100, 60)
    assert cache._mem_bytes <= 1000
    assert cache.get("k49") == b"x" * 100 and cache.get("k0") is None


def test_answers_follow_the_user_at_once_and_background_work_soon(server, media, monkeypatch):
    """A page's answer is reused for a few seconds while background work writes (it writes all the
    time), then sent once more while a fresh one is made; anything the user changes (a POST) makes
    the next answer fresh at once."""
    import time as clock

    cache.clear()
    uploader.scan()
    add = "INSERT INTO files (path,size,mtime,status,updated) VALUES (?,?,?,?,?)"
    store.q(add, ("/x/a.jpg", 1, 1, "uploaded", 1))
    total = lambda: json.loads(get(server, "/api/files")[2])["total"]  # noqa: E731
    first = total()
    store.q(add, ("/x/b.jpg", 1, 1, "uploaded", 2))  # background work
    assert total() == first  # reused for a few seconds
    later = clock.time() + 6
    monkeypatch.setattr(cache.time, "time", lambda: later)
    assert total() == first  # stale: answered at once, made again behind it
    for _ in range(100):
        if total() == first + 1:
            break
        clock.sleep(0.02)
    assert total() == first + 1
    store.q(add, ("/x/c.jpg", 1, 1, "uploaded", 3))
    post(server + "/api/settings", b"{}")  # the user changed something
    assert total() == first + 2


def test_health_reports_the_cache(server, media):
    h = json.loads(get(server, "/api/health")[2])
    assert h["cache"]["backend"].startswith("memory")
    assert {"hits", "misses", "hit_rate", "keys"} <= h["cache"].keys()


# --- status shared by every dashboard


def test_status_body_is_shared_and_refreshes_on_change(media):
    a = sync.status_body()
    assert sync.status_body() is a  # same answer within a second
    store.notify_change()
    assert sync.status_body() is not a


# --- scan now while paused or without an account


def test_scan_while_paused_counts_and_records_time(media):
    config.PAUSE_FILE.touch()
    try:
        store.state["last_scan"] = 0
        uploader.run_round()
        assert store.state["phase"] == "paused"
        assert store.state["last_scan"] > 0
        assert store.state["library"]["files"] == 3
    finally:
        config.PAUSE_FILE.unlink(missing_ok=True)


def test_scan_without_account_is_setup(media):
    for f in config.ACCOUNTS_DIR.glob("*.auth"):
        f.unlink()
    store.state["last_scan"] = 0
    uploader.run_round()
    assert store.state["phase"] == "setup" and store.state["last_scan"] > 0


# --- lighter when nobody is watching


def test_sampling_slows_down_when_unwatched(monkeypatch):
    monkeypatch.setitem(metrics.viewers, "streams", 0)
    monkeypatch.setitem(metrics.viewers, "last_request", 0.0)
    monkeypatch.setitem(store.state, "phase", "idle")
    assert not metrics.watched() and metrics.sample_step() == metrics.IDLE_STEP
    metrics.saw_viewer()
    assert metrics.watched() and metrics.sample_step() == 1
    monkeypatch.setitem(metrics.viewers, "last_request", 0.0)
    monkeypatch.setitem(store.state, "phase", "uploading")
    assert metrics.sample_step() == 1


def test_memory_leaves_out_file_cache(monkeypatch, tmp_path):
    (tmp_path / "memory.current").write_text("1000000\n")
    (tmp_path / "memory.max").write_text("max\n")
    (tmp_path / "memory.stat").write_text("anon 500000\ninactive_file 400000\nactive_file 100000\n")
    monkeypatch.setattr(metrics, "CGROUP", tmp_path)
    used, _ = metrics.read_memory()
    assert used == 600000


# --- thumbnails ahead of time


def test_thumbnails_are_made_ahead_of_time(media, monkeypatch):
    from PIL import Image

    Image.new("RGB", (800, 600), (10, 120, 200)).save(media / "Photos" / "pic.jpg")
    path = str(media / "Photos" / "pic.jpg")
    st = (media / "Photos" / "pic.jpg").stat()
    store.q(
        "INSERT INTO files (path,size,mtime,status,updated) VALUES (?,?,?,?,?)",
        (path, st.st_size, st.st_mtime, "uploaded", 1),
    )
    media_files._thumbs_checked.clear()
    monkeypatch.setitem(store.state, "phase", "idle")
    assert media_files.thumb_some() == 1
    assert sync.media.thumb_path(config.THUMBS, path, st.st_mtime).exists()
    assert media_files.thumb_some() == 0  # nothing left


def test_missing_thumbnail_is_remembered(server, media, monkeypatch):
    cache.clear()
    calls = []
    real = media_files.thumbnail
    monkeypatch.setattr(sync, "thumbnail", lambda n: calls.append(n) or real(n))
    for _ in range(2):
        with pytest.raises(urllib.error.HTTPError) as e:
            get(server, "/api/thumb?path=Videos/c.mp4")
        assert e.value.code == 404
    assert len(calls) == 1  # the second 404 came from the cache


# --- web server


def test_head_requests_for_dashboard_files(server):
    code, headers, body = get(server, "/manifest.webmanifest", "HEAD")
    assert code == 200 and body == b""
    assert headers["Content-Type"] == "application/manifest+json"


def test_manifest_is_installable(server):
    m = json.loads(get(server, "/manifest.webmanifest")[2])
    assert m["name"] == "GP Sync" and m["display"] == "standalone"
    purposes = {(i["sizes"], i.get("purpose", "any")) for i in m["icons"]}
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= purposes
    html = get(server, "/")[2].decode()
    assert 'crossorigin="use-credentials"' in html  # Umbrel's proxy needs the login cookie


def test_pause_then_scan_keeps_paused(server, media):
    post(server + "/api/pause")
    try:
        assert config.PAUSE_FILE.exists()
        post(server + "/api/sync")
        uploader.run_round()
        assert json.loads(get(server, "/api/status")[2])["phase"] == "paused"
    finally:
        config.PAUSE_FILE.unlink(missing_ok=True)
