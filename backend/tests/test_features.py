"""Tests for folders, accounts and other features: folders, accounts, schedule, speed limit, albums, alerts,
thumbnails, file search, duplicates, health and the installable app."""

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from helpers import FAKE_AUTH, FakeClient, post, time_at

import albums
import config
import google_accounts
import media_files
import metrics
import schedule
import settings
import stats
import store
import sync
import uploader

OTHER_AUTH = FAKE_AUTH.replace("test%40example.com", "family%40example.com")


def names(todo):
    return sorted(Path(t[0]).name for t in todo)


# --- wave 1: folders and accounts


def test_default_folders_are_photos_and_videos(media):
    (config.MEDIA / "Downloads").mkdir(exist_ok=True)
    (config.MEDIA / "Downloads" / "movie.mp4").write_bytes(b"m" * 50)
    fmap = google_accounts.folder_map()
    assert fmap["Photos"] == fmap["Videos"] == "test@example.com"
    assert fmap["Downloads"] == ""
    assert "movie.mp4" not in names(uploader.scan())
    assert store.state["folders"]["Downloads"]["files"] == 1  # counted, not backed up


def test_choose_folders(media):
    (config.MEDIA / "Downloads").mkdir(exist_ok=True)
    (config.MEDIA / "Downloads" / "movie.mp4").write_bytes(b"m" * 50)
    settings.update_settings({"folders": {"Downloads": "test@example.com", "Photos": "", "Videos": ""}})
    assert names(uploader.scan()) == ["movie.mp4"]
    settings.update_settings({"folders": {"Downloads": "nobody@example.com"}})  # unknown account: skipped
    assert names(uploader.scan()) == []


def test_second_account_gets_its_own_folder(media):
    google_accounts.save_account(OTHER_AUTH)
    assert [a for a, _ in google_accounts.accounts()] == ["test@example.com", "family@example.com"]
    settings.update_settings({"folders": {"Photos": "test@example.com", "Videos": "family@example.com"}})
    by_account = {Path(p).name: acc for p, _, _, acc in uploader.scan()}
    assert by_account == {"a.jpg": "test@example.com", "b.HEIC": "test@example.com", "c.mp4": "family@example.com"}


def test_moving_a_folder_to_another_account_uploads_again(media):
    google_accounts.save_account(OTHER_AUTH)
    todo = uploader.scan()
    uploader.upload_all(
        FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading", "c.mp4": "uploading"}), todo, "test@example.com"
    )
    assert uploader.scan() == []
    settings.update_settings({"folders": {"Photos": "test@example.com", "Videos": "family@example.com"}})
    assert [(Path(p).name, a) for p, _, _, a in uploader.scan()] == [("c.mp4", "family@example.com")]


def test_replacing_a_login_keeps_account_order(media):
    google_accounts.save_account(OTHER_AUTH)
    google_accounts.save_account(FAKE_AUTH.replace("Token=x", "Token=y"))
    assert google_accounts.accounts()[0][0] == "test@example.com"
    assert google_accounts.remove_account("family@example.com")
    assert [a for a, _ in google_accounts.accounts()] == ["test@example.com"]


def test_legacy_login_becomes_first_account(media):
    for f in config.ACCOUNTS_DIR.glob("*.auth"):
        f.unlink()
    config.LEGACY_AUTH_FILE.write_text(FAKE_AUTH)
    store.q("INSERT OR REPLACE INTO files (path,size,mtime,status) VALUES ('/x/old.jpg',1,1,'uploaded')")
    google_accounts.migrate_accounts()
    assert [a for a, _ in google_accounts.accounts()] == ["test@example.com"]
    assert store.q("SELECT account FROM files WHERE path='/x/old.jpg'") == [("test@example.com",)]
    config.LEGACY_AUTH_FILE.unlink()


def test_accounts_api(server, media):
    code, body = post(server + "/api/auth", b"auth=" + urllib.request.quote(OTHER_AUTH).encode())
    assert code == 200 and json.loads(body)["email"] == "family@example.com"
    with urllib.request.urlopen(server + "/api/status") as r:
        assert json.load(r)["accounts"] == ["test@example.com", "family@example.com"]
    post(server + "/api/accounts/remove", json.dumps({"email": "family@example.com"}).encode())
    assert [a for a, _ in google_accounts.accounts()] == ["test@example.com"]


def test_account_file_named_differently(server, media):
    # A login file whose name is not the email inside it: Health still loads and Remove deletes it.
    odd = config.ACCOUNTS_DIR / "renamed.auth"
    odd.write_text(OTHER_AUTH)
    with urllib.request.urlopen(server + "/api/health") as r:
        accs = {a["email"]: a for a in json.load(r)["accounts"]}
    assert accs["family@example.com"]["login_saved"] > 0
    code, body = post(server + "/api/accounts/remove", json.dumps({"email": "family@example.com"}).encode())
    assert code == 200 and json.loads(body)["ok"] is True and not odd.exists()
    assert [a for a, _ in google_accounts.accounts()] == ["test@example.com"]


# --- wave 1: schedule and speed limit


def at_local_hour(hour, tz=0):
    return 1_800_000_000 // 86400 * 86400 + hour * 3600 - tz * 60 + 60


@pytest.mark.parametrize(
    ("start", "end", "hour", "allowed"),
    [(1, 7, 3, True), (1, 7, 7, False), (1, 7, 0, False), (22, 6, 23, True), (22, 6, 5, True), (22, 6, 12, False)],
)
def test_schedule_window(start, end, hour, allowed):
    st = settings._merge(settings.DEFAULT_SETTINGS, {"schedule": {"enabled": True, "start": start, "end": end}})
    st["tz_offset_min"] = 330
    assert schedule.upload_allowed(st, at_local_hour(hour, 330)) is allowed


def test_schedule_off_always_allows():
    st = settings.get_settings()
    assert schedule.upload_allowed(st, at_local_hour(13))


def test_next_window_opens_at_start_hour():
    st = settings._merge(settings.DEFAULT_SETTINGS, {"schedule": {"enabled": True, "start": 1, "end": 7}})
    t = schedule.next_window(st, at_local_hour(12))
    assert schedule.local_hour(st, t) == 1 and t > at_local_hour(12)


def test_upload_stops_outside_window(media, monkeypatch):
    settings.update_settings({"schedule": {"enabled": True, "start": 1, "end": 2}})
    monkeypatch.setattr(sync, "upload_allowed", lambda st=None, now=None: False)
    uploader.upload_all(FakeClient({}), uploader.scan(), "test@example.com")
    assert store.q("SELECT COUNT(*) FROM files")[0][0] == 0


def test_speed_limit_sleeps(monkeypatch):
    slept = []
    clock = iter([100.0, 100.5])
    monkeypatch.setattr(sync.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(sync.time, "sleep", slept.append)
    t = schedule.Throttle(8)  # 8 Mbps = 1 MB/s
    t(0)
    t(1_000_000)  # 1 MB after 0.5 s: half a second ahead
    assert slept == [pytest.approx(0.5)]
    schedule.Throttle(0)(10**9)  # no limit: never sleeps
    assert len(slept) == 1


# --- settings


def test_settings_validation_and_secrets(media):
    with pytest.raises(ValueError):
        settings.update_settings({"notify": {"ntfy_url": "ntfy.sh/topic"}})
    settings.update_settings({"notify": {"ntfy_url": "https://ntfy.sh/t", "ntfy_token": "secret"}, "albums": "bogus"})
    settings.update_settings({"notify": {"ntfy_token": ""}, "speed_limit_mbps": "12.5"})  # empty keeps the secret
    st = settings.get_settings()
    assert st["notify"]["ntfy_token"] == "secret" and st["albums"] == "off" and st["speed_limit_mbps"] == 12.5
    pub = settings.public_settings()
    assert pub["notify"]["ntfy_token"] == "" and pub["notify"]["ntfy_token_set"] is True
    assert settings.DEFAULT_SETTINGS["notify"]["ntfy_token"] == ""  # defaults untouched


def test_settings_api(server, media):
    code, body = post(server + "/api/settings", json.dumps({"schedule": {"enabled": True, "start": 25}}).encode())
    assert code == 200 and json.loads(body)["settings"]["schedule"]["start"] == 1
    assert post(server + "/api/settings", b"{not json")[0] == 400
    with urllib.request.urlopen(server + "/api/settings") as r:
        assert json.load(r)["schedule"]["enabled"] is True


# --- wave 2: albums, file search, thumbnails


@pytest.mark.parametrize(
    ("name", "mode", "album"),
    [
        ("Photos/iPhone/13/x.jpg", "top", "iPhone"),
        ("Photos/iPhone/13/x.jpg", "parent", "13"),
        ("Photos/x.jpg", "top", "Photos"),
        ("Photos/Goa Trip/x.jpg", "parent", "Goa Trip"),
        ("Photos/Goa Trip/x.jpg", "off", None),
    ],
)
def test_album_name(name, mode, album):
    assert albums.album_name(str(config.MEDIA / name), mode) == album


class FakeApi:
    def __init__(self, fail_add=False):
        self.calls, self.fail_add = [], fail_add

    def create_album(self, album_name, media_keys):
        self.calls.append(("create", album_name, list(media_keys)))
        return f"album-{album_name}"

    def add_media_to_album(self, album_media_key, media_keys):
        if self.fail_add:
            raise RuntimeError("album was deleted")
        self.calls.append(("add", album_media_key, list(media_keys)))


def test_albums_are_created_once_then_reused(media):
    client = FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading", "c.mp4": "uploading"})
    client.api = FakeApi()
    settings.update_settings({"albums": "top"})
    uploader.upload_all(client, uploader.scan())
    assert ("create", "trip", ["media-key"]) in client.api.calls
    albums.flush_albums(client, "test@example.com", {"trip": ["k2"]})
    assert client.api.calls[-1] == ("add", "album-trip", ["k2"])
    client.api.fail_add = True  # deleted in Google Photos: a new album is made
    albums.flush_albums(client, "test@example.com", {"trip": ["k3"]})
    assert client.api.calls[-1] == ("create", "trip", ["k3"])


def test_file_search(server, media):
    uploader.upload_all(
        FakeClient({"a.jpg": "uploading", "b.HEIC": "skipped", "c.mp4": KeyError("bad")}), uploader.scan()
    )
    res = media_files.list_files(query="trip")
    assert [i["name"] for i in res["items"]] == ["Photos/trip/a.jpg"]
    assert res["items"][0]["google_url"] == "https://photos.google.com/photo/media-key"
    assert [i["name"] for i in media_files.list_files(status="failed")["items"]] == ["Videos/c.mp4"]
    assert media_files.list_files(folder="Photos")["total"] == 2
    assert [i["size"] for i in media_files.list_files(sort="size")["items"]] == [300, 200, 100]
    with urllib.request.urlopen(server + "/api/files?q=HEIC&limit=abc") as r:
        assert json.load(r)["items"][0]["status"] == "exists"


def test_thumbnails(server, media):
    from PIL import Image

    Image.new("RGB", (1200, 800), "orange").save(config.MEDIA / "Photos" / "big.jpg", quality=90)
    with urllib.request.urlopen(server + "/api/thumb?path=Photos/big.jpg") as r:
        assert r.headers["Content-Type"] == "image/webp"
        thumb = Image.open(__import__("io").BytesIO(r.read()))
        assert max(thumb.size) == 320
    # The sharp size, for dense screens and big tiles.
    with urllib.request.urlopen(server + "/api/thumb?path=Photos/big.jpg&w=640") as r:
        assert max(Image.open(__import__("io").BytesIO(r.read())).size) == 640
    for bad in ("../../etc/passwd", "Photos/missing.jpg", "Photos/trip/../../../x.jpg"):
        assert post(server + "/api/thumb?path=" + bad)[0] in (404, 501)  # POST not allowed
        try:
            urllib.request.urlopen(server + "/api/thumb?path=" + urllib.request.quote(bad))
            raise AssertionError("should be 404")
        except urllib.error.HTTPError as e:
            assert e.code == 404


def test_video_thumbnail_is_a_frame_of_the_video(media):
    """A video gets a thumbnail from its own frames (PyAV), uploaded or not: no Google needed."""
    import av
    from PIL import Image

    path = config.MEDIA / "Videos" / "clip.mp4"
    with av.open(str(path), "w") as out:
        stream = out.add_stream("mpeg4", rate=10)
        stream.width, stream.height, stream.pix_fmt = 160, 90, "yuv420p"
        for _ in range(30):
            frame = av.VideoFrame.from_image(Image.new("RGB", (160, 90), "red"))
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
    thumb = Image.open(media_files.thumbnail("Videos/clip.mp4"))
    assert thumb.size == (160, 90)  # small videos aren't blown up
    r, g, b = thumb.convert("RGB").getpixel((80, 45))
    assert r > 200 and g < 60 and b < 60


def test_video_thumbnail_comes_from_google(media, monkeypatch):
    import io

    from gpmc.api import Api
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (640, 360), "blue").save(buf, "JPEG")
    monkeypatch.setattr(Api, "get_thumbnail", lambda self, key, width=None: buf.getvalue())
    uploader.upload_all(
        FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading", "c.mp4": "uploading"}), uploader.scan()
    )
    target = media_files.thumbnail("Videos/c.mp4")
    assert target and target.suffix == ".webp"


# --- wave 3: alerts, weekly summary, health


@pytest.fixture
def ntfy_server():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    got = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            got.append(
                {"path": self.path, "title": self.headers["Title"], "auth": self.headers["Authorization"], "body": body}
            )
            self.send_response(200)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/backups", got
    srv.shutdown()
    srv.server_close()


def test_ntfy_alert(ntfy_server):
    import notify

    url, got = ntfy_server
    res = notify.send_now({"ntfy_url": url, "ntfy_token": "tk"}, "Hello", "World", "tada")
    assert res == {"ntfy": "ok"}
    assert got == [{"path": "/backups", "title": "Hello", "auth": "Bearer tk", "body": "World"}]


def test_telegram_alert(monkeypatch):
    import notify

    seen = []

    class Resp:
        def close(self):
            pass

    monkeypatch.setattr(notify.urllib.request, "urlopen", lambda req, timeout: seen.append(req) or Resp())
    res = notify.send_now({"telegram_token": "123:abc", "telegram_chat": "42"}, "T", "M")
    assert res == {"telegram": "ok"}
    assert seen[0].full_url == "https://api.telegram.org/bot123:abc/sendMessage"
    assert json.loads(seen[0].data) == {"chat_id": "42", "text": "T\nM"}
    assert notify.send_now({}, "T", "M") == {}


def test_alert_events(media, monkeypatch):
    sent = []
    monkeypatch.setattr(sync.notify, "send", lambda cfg, title, message, tags="", on_done=None: sent.append(title))
    settings.update_settings({"notify": {"ntfy_url": "https://ntfy.sh/x", "round_min": 2, "on_gave_up": True}})
    for _ in range(config.MAX_ATTEMPTS):
        todo = [t for t in uploader.scan() if Path(t[0]).name == "c.mp4"]
        uploader.upload_all(FakeClient({"c.mp4": KeyError("bad")}), todo)
    assert sent.count("GP Sync: gave up on a file") == 1
    uploader.upload_all(FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading"}), uploader.scan())
    assert sent[-1] == "GP Sync: backup done"
    settings.update_settings({"notify": {"on_round": False}})
    sent.clear()
    store.q("DELETE FROM files")
    uploader.upload_all(
        FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading", "c.mp4": "uploading"}), uploader.scan()
    )
    assert sent == []


def test_login_rejected_alert_once(media, monkeypatch):
    import requests

    sent = []
    monkeypatch.setattr(sync.notify, "send", lambda cfg, title, message, tags="", on_done=None: sent.append(title))
    resp = requests.Response()
    resp.status_code = 403
    for _ in range(3):
        err = requests.HTTPError(response=resp)
        uploader.upload_all(FakeClient({"a.jpg": err, "b.HEIC": err, "c.mp4": err}), uploader.scan()[:1])
    assert sent == ["GP Sync: login rejected"]
    assert "rejected the login" in store.state["error"]  # Uptime Kuma watches for this text


def test_weekly_summary_schedule(media, monkeypatch, clean_stats):
    sent = []
    monkeypatch.setattr(sync.notify, "send", lambda cfg, title, message, tags="", on_done=None: sent.append(message))
    store.q("DELETE FROM meta WHERE k='weekly_sent'")
    settings.update_settings({"tz_offset_min": 330, "notify": {"ntfy_url": "https://ntfy.sh/x"}})
    monday_0830 = time_at("2026-11-02 08:30") - 330 * 60  # 08:30 in India
    monkeypatch.setattr(sync.time, "time", lambda: monday_0830)
    metrics.add_stats(monday_0830 - 2 * 86400, photos=5, photo_bytes=2048)  # Saturday
    assert uploader.weekly_summary(now=monday_0830) is None  # before 09:00
    msg = uploader.weekly_summary(now=monday_0830 + 3600)
    assert "5 photos" in msg and sent == [msg]
    assert uploader.weekly_summary(now=monday_0830 + 7200) is None  # only once a week
    monkeypatch.setattr(sync.time, "time", lambda: monday_0830 + 7 * 86400)
    assert uploader.weekly_summary(now=monday_0830 + 7 * 86400 + 3600) is not None  # next Monday


def test_health(server, media, monkeypatch):
    from gpmc.api import Api

    with urllib.request.urlopen(server + "/api/health") as r:
        h = json.load(r)
    assert h["version"] and h["stats_engine"].startswith("Turso") and h["disk_data"]["free"] > 0
    assert h["accounts"][0]["email"] == "test@example.com"
    monkeypatch.setattr(Api, "bearer_token", property(lambda self: "token"))
    code, body = post(server + "/api/health/check-login")
    assert code == 200 and json.loads(body) == {"test@example.com": "ok"}


# --- wave 4: duplicates and the installable app


def test_duplicate_finder(media):
    (config.MEDIA / "Photos" / "copy.jpg").write_bytes(b"x" * 100)  # same bytes as trip/a.jpg
    uploader.upload_all(
        FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading", "c.mp4": "uploading", "copy.jpg": "skipped"}),
        uploader.scan(),
    )
    d = media_files.duplicates()
    assert d["wasted"] == 100
    assert sorted(d["groups"][0]["files"]) == ["Photos/copy.jpg", "Photos/trip/a.jpg"]


def test_hasher_fingerprints_old_uploads(media):
    path = str(config.MEDIA / "Photos" / "trip" / "a.jpg")
    st = Path(path).stat()
    store.q(
        "INSERT INTO files (path,size,mtime,status,account) VALUES (?,?,?,'uploaded','test@example.com')",
        (path, st.st_size, st.st_mtime),
    )
    store.state["phase"] = "idle"
    assert media_files.hash_some() == 1
    assert (
        store.q("SELECT sha1 FROM files WHERE path=?", (path,))[0][0]
        == __import__("hashlib").sha1(b"x" * 100).hexdigest()
    )
    assert media_files.hash_some() == 0


def test_installable_app(server):
    with urllib.request.urlopen(server + "/manifest.webmanifest") as r:
        m = json.load(r)
    assert m["display"] == "standalone"
    for icon in m["icons"]:
        with urllib.request.urlopen(server + "/" + icon["src"]) as r:
            assert r.status == 200
    with urllib.request.urlopen(server + "/sw.js") as r:
        assert "javascript" in r.headers["Content-Type"]
    with urllib.request.urlopen(server + "/apple-touch-icon.png") as r:
        assert r.headers["Content-Type"] == "image/png"


# --- 1.6: activity history, resources, latency


def test_activity_is_saved_and_filtered(media):
    store.sq("DELETE FROM events")
    uploader.upload_all(
        FakeClient({"a.jpg": "uploading", "b.HEIC": "skipped", "c.mp4": KeyError("bad")}), uploader.scan()
    )
    store.log("Settings saved", "info")
    everything = stats.activity()["items"]
    assert [e["kind"] for e in everything][:1] == ["info"]  # newest first
    assert [e["name"] for e in stats.activity("uploaded")["items"]] == ["Photos/trip/a.jpg"]
    assert [e["name"] for e in stats.activity("exists")["items"]] == ["Photos/b.HEIC"]
    assert len(stats.activity("failed")["items"]) == 1
    assert stats.activity(query="b.HEIC")["items"][0]["kind"] == "exists"
    oldest = everything[-1]["time"]
    assert stats.activity(before=oldest)["items"] == []


def test_activity_api(server, media):
    store.sq("DELETE FROM events")
    store.log("Uploaded Photos/x.jpg", "uploaded", "Photos/x.jpg")
    with urllib.request.urlopen(server + "/api/activity?kind=uploaded&limit=5") as r:
        assert json.load(r)["items"][0]["name"] == "Photos/x.jpg"


def test_old_activity_is_pruned():
    store.sq("DELETE FROM events")
    store.save_event(sync.time.time() - (stats.EVENT_DAYS + 1) * 86400, "info", "ancient")
    store.save_event(sync.time.time(), "info", "fresh")
    stats.init_events()
    assert [e["text"] for e in stats.activity()["items"]] == ["fresh"]


def test_resource_readers():
    assert metrics.read_cpu_seconds() > 0
    used, limit = metrics.read_memory()
    assert 0 < used <= limit
    rd, wr = metrics.read_io()
    assert rd >= 0 and wr >= 0
    r = metrics.resources_json()
    assert {"cpu", "mem", "mem_limit", "cores", "latency"} <= r.keys()


def test_latency_measurement():
    import socket

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    assert metrics.measure_latency(("127.0.0.1", srv.getsockname()[1])) >= 0
    srv.close()
    assert metrics.measure_latency(("127.0.0.1", 9), timeout=1) is None  # nothing listening


# --- folders and devices


def test_folder_report_counts_any_folder(media):
    (media / "Photos" / "trip" / "day2").mkdir(exist_ok=True)
    (media / "Photos" / "trip" / "day2" / "d.mov").write_bytes(b"v" * 50)
    uploader.scan()
    store.state["last_scan"] = time.time()
    top = sync.folder_report("", "folders", 7)
    names = {c["name"]: c for c in top["children"]}
    assert names["Photos"]["photos"] == 2 and names["Photos"]["videos"] == 1 and names["Photos"]["has_sub"]
    assert names["Videos"]["videos"] == 1
    assert top["total"]["files"] == 4 and top["total"]["new_day"] == 4

    photos = sync.folder_report("Photos", "folders", 7)
    kids = {c["name"]: c for c in photos["children"]}
    assert kids["trip"]["files"] == 2 and kids["trip"]["has_sub"]
    assert kids[""]["files"] == 1  # b.HEIC sits in Photos itself
    assert photos["daily"][-1] == {
        "day": photos["today"],
        "photos": 2,
        "videos": 1,
        "backed_up": 0,
        "waiting": 3,
        "failed": 0,
    }
    assert sum(kids["trip"]["series"]) == 2

    deep = sync.folder_report("Photos/trip/day2", "folders", 7)
    assert deep["total"]["videos"] == 1 and deep["children"][0]["name"] == ""


def test_folder_report_groups_devices(media):
    for dev in ("Pixel", "Pixel (2)"):
        (media / "Photos" / dev / "0a").mkdir(parents=True, exist_ok=True)
        (media / "Photos" / dev / "0a" / f"{dev}.jpg").write_bytes(b"p" * 10)
    (media / "Documents" / "Phone").mkdir(parents=True, exist_ok=True)
    (media / "Documents" / "Phone" / "x.jpg").write_bytes(b"d" * 10)  # not a backed-up folder
    uploader.scan()
    r = sync.folder_report("", "devices", 30)
    devices = {c["name"]: c for c in r["children"]}
    assert devices["Pixel"]["files"] == 2
    assert devices["Pixel"]["folders"] == ["Photos/Pixel", "Photos/Pixel (2)"]
    assert "Phone" not in devices


def test_folder_report_dates_files_by_arrival(media):
    old = time.time() - 40 * 86400
    os.utime(media / "Videos" / "c.mp4", (old, old))  # copied with its original date kept
    uploader.scan()
    r = sync.folder_report("Videos", "folders", 30)
    assert r["total"]["new"] == 1  # it still arrived today


def test_daily_tracking_filters_by_timezone_and_status(media, monkeypatch):
    now = 1_700_000_000
    monkeypatch.setitem(store.state, "last_scan", now)
    monkeypatch.setitem(
        store.state,
        "index",
        [
            ("Photos/Phone/a.jpg", False, 10, now, False, now),
            ("Photos/Phone/b.mov", True, 20, now, False, now),
            ("Photos/Phone/c.jpg", False, 30, now - 86400, False, now),
            ("Photos/loose.jpg", False, 40, now, False, now),
        ],
    )
    store.q("INSERT INTO files (path, status) VALUES (?, 'uploaded')", (str(media / "Photos/Phone/a.jpg"),))
    store.q("INSERT INTO files (path, status) VALUES (?, 'failed')", (str(media / "Photos/Phone/b.mov"),))
    report = sync.folder_report("Photos/Phone", "folders", 7, 330, now)
    today = report["today"]
    assert report["daily"][-1] == {"day": today, "photos": 1, "videos": 1, "backed_up": 1, "waiting": 0, "failed": 1}
    result = sync.folder_files("Photos/Phone", day=today, tz_offset_min=330)
    assert result["total"] == 2 and result["counts"]["failed"] == 1
    assert sync.folder_files("", day=today, tz_offset_min=330, group="devices")["total"] == 2
    with pytest.raises(ValueError, match="bad day"):
        sync.folder_files(day="2023-02-30")


def test_folders_api_rejects_unsafe_paths(media, server):
    uploader.scan()
    with urllib.request.urlopen(f"{server}/api/folders?path=Photos") as r:
        assert json.load(r)["total"]["files"] == 2
    with pytest.raises(urllib.error.HTTPError) as bad:
        urllib.request.urlopen(f"{server}/api/folders?path=../etc")
    assert bad.value.code == 400


def test_backup_app_buckets_are_hidden_and_files_listed(media):
    for b in ("0a", "1f", "b2", "ff"):
        (media / "Photos" / "iPhone" / b).mkdir(parents=True, exist_ok=True)
        (media / "Photos" / "iPhone" / b / f"{b}.jpg").write_bytes(b"p" * 10)
    uploader.scan()
    store.state["last_scan"] = time.time()
    r = sync.folder_report("Photos/iPhone", "folders", 30)
    assert r["buckets"] and r["children"] == [] and r["total"]["files"] == 4
    photos = {c["name"]: c for c in sync.folder_report("Photos", "folders", 30)["children"]}
    assert photos["iPhone"]["device"] and not photos["trip"]["device"]
    devices = sync.folder_report("", "devices", 30)["children"]
    assert len(next(d for d in devices if d["name"] == "iPhone")["recent"]) == 4

    # Nothing is uploaded yet: the files still show, as waiting (Library would be empty).
    f = sync.folder_files("Photos/iPhone")
    assert f["total"] == 4 and {i["state"] for i in f["items"]} == {"waiting"}
    store.q("INSERT INTO files (path, size, mtime, status) VALUES (?, 10, 0, 'uploaded')",
           (str(media / "Photos/iPhone/0a/0a.jpg"),))  # fmt: skip
    store.q("INSERT INTO files (path, size, mtime, status, error) VALUES (?, 10, 0, 'failed', 'bad file')",
           (str(media / "Photos/iPhone/ff/ff.jpg"),))  # fmt: skip
    f = sync.folder_files("Photos/iPhone")
    assert f["counts"] == {"all": 4, "backed_up": 1, "waiting": 2, "failed": 1, "photo": 4, "video": 0}
    assert [i["name"] for i in sync.folder_files("Photos/iPhone", status="failed")["items"]] == [
        "Photos/iPhone/ff/ff.jpg"
    ]
    assert sync.folder_files("Photos/iPhone", status="failed")["items"][0]["error"] == "bad file"
    assert sync.folder_files("Photos/iPhone", kind="video")["total"] == 0
    assert sync.folder_files("Photos/iPhone", limit=2, offset=3)["items"][0]["name"].endswith(".jpg")


def test_overview_only_counts_backed_up_folders(media):
    (media / "Downloads" / "Film").mkdir(parents=True, exist_ok=True)
    (media / "Downloads" / "Film" / "poster.jpg").write_bytes(b"d" * 10)
    uploader.scan()
    store.state["last_scan"] = time.time()
    top = sync.folder_report("", "folders", 30)
    assert {c["name"] for c in top["children"]} == {"Photos", "Videos"}  # Downloads isn't backed up
    assert top["total"]["files"] == 3
    assert top["not_backed_up"] == [{"name": "Downloads", "files": 1}]
    assert sync.folder_files("")["total"] == 3
    # Opened on purpose, it still shows what's in it.
    assert sync.folder_files("Downloads")["total"] == 1
    assert sync.folder_report("Downloads", "folders", 30)["total"]["files"] == 1


# --- upload priority


def test_priority_folders_upload_first(media):
    (media / "Photos" / "zz-phone").mkdir()
    (media / "Photos" / "zz-phone" / "z.jpg").write_bytes(b"z" * 10)
    names = lambda todo: [config.rel(p) for p, *_ in todo]  # noqa: E731
    assert names(uploader.scan())[0] != "Photos/zz-phone/z.jpg"  # usual order: by folder name
    st = settings.update_settings({"priority": ["Photos/zz-phone", "../etc", "Photos/zz-phone", "Videos"]})
    assert st["priority"] == ["Photos/zz-phone", "Videos"]  # unsafe and repeated ones dropped
    order = names(uploader.scan(st))
    assert order[:2] == ["Photos/zz-phone/z.jpg", "Videos/c.mp4"]
    settings.update_settings({"priority": []})


def test_priority_change_reorders_a_running_round(media):
    todo = uploader.scan()
    seen = []
    queue = uploader.UploadQueue(todo)
    seen.append(config.rel(next(queue)[0]))
    settings.update_settings({"priority": ["Videos"]})  # changed while uploading
    seen += [config.rel(item[0]) for item in queue]
    assert seen[1] == "Videos/c.mp4" and len(seen) == len(todo)
    settings.update_settings({"priority": []})


def test_parallel_uploads(media):
    """Several files go up at once; every one is recorded and counted, and an outage stops new ones."""
    import threading

    settings.update_settings({"upload_workers": 3})
    at_once, peak, lock = [0], [0], threading.Lock()
    gate = threading.Barrier(3, timeout=5)

    class Slow(FakeClient):
        def _upload_file(self, file_path, *a, **k):
            with lock:
                at_once[0] += 1
                peak[0] = max(peak[0], at_once[0])
            gate.wait()  # all three are uploading at the same moment
            try:
                return super()._upload_file(file_path, *a, **k)
            finally:
                with lock:
                    at_once[0] -= 1

    uploader.upload_all(Slow({"a.jpg": "uploading", "b.HEIC": "uploading", "c.mp4": "skipped"}), uploader.scan())
    assert peak[0] == 3
    statuses = dict(store.q("SELECT path, status FROM files"))
    assert sorted(statuses.values()) == ["exists", "uploaded", "uploaded"]
    assert store.state["done"] == 3 and store.state["uploading"] == {} and store.state["current"] is None
    assert settings.update_settings({"upload_workers": 99})["upload_workers"] == settings.UPLOAD_MAX_WORKERS


def test_time_zone_setting(monkeypatch):
    monkeypatch.delenv("TZ", raising=False)
    store.q("DELETE FROM meta WHERE k='settings'")
    assert settings.timezone_name() == ""  # nothing known yet: the saved offset is used as it is
    settings.update_settings({"system_timezone": "Asia/Kolkata"})  # the dashboard device's zone
    st = settings.get_settings()
    assert settings.timezone_name(st) == "Asia/Kolkata" and st["tz_offset_min"] == 330
    settings.update_settings({"timezone": "America/New_York"})  # chosen in Settings: wins
    jan, jul = 1_767_225_600, 1_783_036_800  # 2026-01-01 and 2026-07-01
    assert settings.zone_offset_min("America/New_York", jan) == -300
    assert settings.zone_offset_min("America/New_York", jul) == -240  # daylight saving
    assert sync.status_json()["tz"]["name"] == "America/New_York"
    with pytest.raises(ValueError, match="Unknown time zone"):
        settings.update_settings({"timezone": "Mars/Olympus"})
    settings.update_settings({"timezone": ""})  # back to the system default
    assert settings.timezone_name() == "Asia/Kolkata"
    monkeypatch.setenv("TZ", "Europe/Berlin")  # TZ given to the app: that is the system default
    assert settings.system_timezone() == "Europe/Berlin"
    store.q("DELETE FROM meta WHERE k='settings'")
