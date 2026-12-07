"""Running anywhere, not only on Umbrel: host name, default folders, excluded folders,
an optional password and the upload folder found among the media folders."""

import base64
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from helpers import FAKE_AUTH

import config
import google_accounts
import phone_uploads
import settings
import sync
import uploader


def get(server, path, auth=None):
    headers = {"Authorization": "Basic " + base64.b64encode(auth.encode()).decode()} if auth else {}
    try:
        with urllib.request.urlopen(urllib.request.Request(server + path, headers=headers)) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_status_says_what_the_machine_is_called(media):
    assert json.loads(sync.status_body())["host"] == config.HOST_NAME == "this server"


def test_platform_is_generic_unless_set(media):
    body = json.loads(sync.status_body())
    assert body["platform"] == config.PLATFORM == "docker"
    space = body["space"]
    assert space["media"]["total"] >= space["media"]["free"] > 0
    assert space["data"] and isinstance(space["same"], bool)


def test_excluded_folders_are_not_backed_up(media, monkeypatch):
    for d in ("@eaDir", "encoded-video", "#recycle"):
        (media / "Photos" / d).mkdir(exist_ok=True)
        (media / "Photos" / d / "x.jpg").write_bytes(b"x" * 10)
    (media / "Photos" / "keep.jpg").write_bytes(b"k" * 10)
    names = {os.path.basename(p) for p, *_ in uploader.scan()}
    assert "keep.jpg" in names and "x.jpg" not in names
    monkeypatch.setattr(config, "EXCLUDE", ("keep.*",))
    names = {os.path.basename(p) for p, *_ in uploader.scan()}
    assert "keep.jpg" not in names and "x.jpg" in names


def test_any_folder_names_are_backed_up(media, monkeypatch):
    """An Immich library or any other folder: with no Photos/Videos folder, everything counts."""
    tops = ["Immich", "Phone"]
    assert set(google_accounts.folder_map(tops=tops).values()) == {"test@example.com"}
    monkeypatch.setattr(config, "DEFAULT_FOLDERS", ("Phone",))
    m = google_accounts.folder_map(tops=tops)
    assert m["Phone"] == "test@example.com" and m["Immich"] == ""


def test_password_protects_everything(server, media, monkeypatch):
    monkeypatch.setattr(config, "PASSWORD", "s3cret")
    assert get(server, "/api/status")[0] == 401
    assert get(server, "/api/status", "any:wrong")[0] == 401
    code, body = get(server, "/api/status", "me:s3cret")  # scripts: curl -u any:PASSWORD
    assert code == 200 and json.loads(body)["auth"] is True


def test_sign_in_page_and_cookie(server, media, monkeypatch):
    import http.client
    import urllib.parse

    monkeypatch.setattr(config, "PASSWORD", "s3cret")
    monkeypatch.setattr(sync, "WRONG_PASSWORD_DELAY", 0)
    host = urllib.parse.urlsplit(server).netloc

    def call(method, path, body=None, cookie=None):
        c = http.client.HTTPConnection(host)
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
        if cookie:
            headers["Cookie"] = cookie
        c.request(method, path, body, headers)
        r = c.getresponse()
        r.read()
        return r.status, r.getheader("Location"), r.getheader("Set-Cookie")

    assert call("GET", "/")[:2] == (303, "login")  # pages go to the sign-in page
    assert call("GET", "/login")[0] == 200
    assert call("POST", "/login", "password=nope")[1] == "login?e=1"
    code, where, cookie = call("POST", "/login", "password=s3cret")
    assert (code, where) == (303, "./") and "HttpOnly" in cookie
    jar = cookie.split(";")[0]
    assert call("GET", "/api/status", cookie=jar)[0] == 200
    assert call("GET", "/", cookie=jar)[0] == 200
    assert "Max-Age=0" in call("POST", "/logout", cookie=jar)[2]
    monkeypatch.setattr(config, "PASSWORD", "changed")  # a new password ends old sign-ins
    assert call("GET", "/api/status", cookie=jar)[0] == 401


def test_no_password_by_default(server, media):
    assert get(server, "/api/status")[0] == 200


def test_upload_folder_is_found_among_media_folders(media, monkeypatch, tmp_path):
    inside = media / "Photos" / "Uploads"
    inside.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "UPLOAD_DIR", inside)
    assert phone_uploads.upload_folder_name() == "Photos/Uploads"
    elsewhere = tmp_path / "Uploads"
    elsewhere.mkdir()
    monkeypatch.setattr(config, "UPLOAD_DIR", elsewhere)
    assert phone_uploads.upload_folder_name() == ""  # not inside a backed-up folder
    assert phone_uploads.upload_info()["synced"] is False


def _post_from(server, path, body, headers):
    req = urllib.request.Request(server + path, data=body.encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_other_websites_cannot_change_anything(server, media):
    """With no password, a page on another site must not add an account or move folders to it
    (a plain form post or text/plain JSON needs no CORS check, so the server has to refuse it)."""
    evil = "auth=" + urllib.parse.quote(FAKE_AUTH.replace("test%40example.com", "evil%40example.com"))
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    for headers in (
        {"Origin": "https://evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "same-site", "Origin": "http://127.0.0.1:9999"},
    ):
        assert _post_from(server, "/api/auth", evil, {**form, **headers}) == 403
        assert _post_from(server, "/api/settings", '{"folders": {"Photos": ["x"]}}', headers) == 403
    assert [a for a, _ in google_accounts.accounts()] == ["test@example.com"]
    assert settings.get_settings()["folders"] in (None, {})


def test_own_dashboard_and_scripts_still_work(server, media):
    host = urllib.parse.urlsplit(server).netloc
    name = host.split(":")[0]
    proxied = {"Origin": f"http://{name}:9999", "X-Forwarded-Host": f"{name}:9999"}
    rewritten = {"Sec-Fetch-Site": "same-origin", "Origin": "http://umbrel.local:8527"}  # proxy changed Host
    same = [{}, {"Origin": server}, {"Sec-Fetch-Site": "same-origin", "Origin": server}, proxied, rewritten]
    for headers in same:  # a script, the dashboard, and the dashboard behind a proxy on another port
        assert _post_from(server, "/api/sync", "", headers) == 200
    assert _post_from(server, "/share", "", {"Sec-Fetch-Site": "cross-site"}) != 403  # the phone's share sheet


def _get_as(server, host, path="/api/status", auth=None):
    """GET with the Host a browser would send for the page's address (a rebinding page sends its own)."""
    import http.client

    c = http.client.HTTPConnection(urllib.parse.urlsplit(server).netloc)
    headers = {"Host": host}
    if auth:
        headers["Authorization"] = "Basic " + base64.b64encode(auth.encode()).decode()
    c.request("GET", path, headers=headers)
    r = c.getresponse()
    r.read()
    return r.status


def test_a_rebinding_page_cannot_read_anything(server, media):
    """Without a password, a page on another site whose name now points at this server
    (DNS rebinding) is same-origin to the browser: only names a home network uses get answers."""
    for host in ("evil.example", "evil.example:8527", "photos.attacker.com"):
        assert _get_as(server, host) == 403
        assert _get_as(server, host, "/api/media?path=Photos/b.HEIC") == 403
    for host in ("192.168.1.20:8527", "[fd00::1]:8527", "localhost:8527", "umbrel", "nas.local",
                 "pi.lan", "box.home.arpa", "srv.internal", "umbrel.tail1234.ts.net", ""):  # fmt: skip
        assert _get_as(server, host) == 200, host


def test_allowed_hosts_adds_names_and_star_turns_the_check_off(server, media, monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_HOSTS", ("photos.example.com", ".mydomain.net"))
    assert _get_as(server, "photos.example.com") == 200
    assert _get_as(server, "gp.mydomain.net:443") == 200
    assert _get_as(server, "evil.example") == 403
    monkeypatch.setattr(config, "ALLOWED_HOSTS", ("*",))
    assert _get_as(server, "evil.example") == 200


def test_host_check_is_off_with_a_password_or_on_umbrel(server, media, monkeypatch):
    monkeypatch.setattr(config, "PLATFORM", "umbrel")  # Umbrel's own sign-in sits in front
    assert _get_as(server, "evil.example") == 200
    monkeypatch.setattr(config, "PLATFORM", "docker")
    monkeypatch.setattr(config, "PASSWORD", "s3cret")  # a rebinding page never has the sign-in
    assert _get_as(server, "photos.example.com", auth="me:s3cret") == 200
