"""Pause lets the file under way finish, then stops; Sync pauses accounts one by one."""

import json

import pytest
from helpers import FakeClient, post
from test_accounts import SECOND

import config
import google_accounts
import live_photos
import pausing
import settings
import store
import sync
import uploader


@pytest.fixture
def two(media):
    store.q("DELETE FROM copies")
    google_accounts.save_account(SECOND)
    yield ["test@example.com", "two@example.com"]
    for a in ("test@example.com", "two@example.com"):
        store.meta_set(f"uploads_paused:{a}", "0")
    config.PAUSE_FILE.unlink(missing_ok=True)
    store.q("DELETE FROM copies")


def test_pause_lets_the_file_under_way_finish(media):
    """Pausing waits for the file being sent: it finishes and is saved, then no new file starts."""
    todo = uploader.scan()
    started = []

    class PauseMidFile(FakeClient):
        def _upload_file(self, file_path, *a, **k):
            started.append(file_path.name)
            config.PAUSE_FILE.touch()  # the user taps Pause while this file is sending
            return super()._upload_file(file_path, *a, **k)

    uploader.upload_all(PauseMidFile({p.rsplit("/", 1)[-1]: "uploading" for p, *_ in todo}), todo)
    assert len(started) == 1  # nothing new started after the pause
    assert store.q("SELECT path FROM files WHERE status='uploaded'") == [(todo[0][0],)]  # it finished
    assert store.state["done"] == 1


def test_pause_one_account_then_all(two):
    a, b = two
    pausing.set_uploads_paused(a, True)
    assert live_photos.uploads_paused(a) and not live_photos.uploads_paused(b) and not config.PAUSE_FILE.exists()
    assert pausing.paused_upload_accounts() == [a]
    pausing.set_uploads_paused(b, True)  # every account paused: the same as Pause all
    assert config.PAUSE_FILE.exists() and store.meta_get(f"uploads_paused:{a}") == "0"
    pausing.set_uploads_paused(a, False)  # resume one while all are paused: the other stays paused
    assert not config.PAUSE_FILE.exists() and pausing.paused_upload_accounts() == [b]
    pausing.pause_uploads(False)  # Resume all
    assert pausing.paused_upload_accounts() == []


def test_paused_account_waits_while_the_other_uploads(two, monkeypatch):
    settings.update_settings({"folders": {"Photos": two}})
    pausing.set_uploads_paused("two@example.com", True)
    client = FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading"})
    monkeypatch.setattr(uploader, "_reclaim_client", lambda account: client)
    uploader.run_round()
    assert "two@example.com" not in store.state["lanes"]
    assert store.state["lanes"]["test@example.com"]["phase"] == "done"
    assert store.q("SELECT COUNT(*) FROM copies")[0][0] == 0  # nothing sent to the paused account


def test_pause_api_per_account_and_all(two, server):
    a, b = two
    code, body = post(server + "/api/pause", json.dumps({"account": b, "paused": True}).encode())
    assert code == 200 and json.loads(body)["paused_accounts"] == [b]
    status = json.loads(sync.status_body())
    assert status["paused_accounts"] == [b] and not status["paused"]
    assert post(server + "/api/pause", json.dumps({"account": "who@x.com", "paused": True}).encode())[0] == 404
    post(server + "/api/pause")  # Pause all
    assert config.PAUSE_FILE.exists() and pausing.paused_upload_accounts() == [a, b]
    post(server + "/api/pause")  # Resume all clears the per-account pause too
    assert not config.PAUSE_FILE.exists() and pausing.paused_upload_accounts() == []


def test_pause_everything_resumes_paused_accounts(two):
    pausing.set_uploads_paused("two@example.com", True)
    pausing.pause_all(True)
    assert config.PAUSE_FILE.exists()
    pausing.pause_all(False)
    assert pausing.paused_upload_accounts() == []


def test_pause_one_job_in_every_account(two, server):
    a, b = two
    for job, key in (("freed", "reclaim_paused"), ("fixed", "dates_paused"), ("snapchat", "snap_paused")):
        code, body = post(server + "/api/jobs/pause", json.dumps({"job": job, "paused": True}).encode())
        assert code == 200 and json.loads(body)["jobs_paused"][job]
        assert store.meta_get(f"{key}:{a}") == store.meta_get(f"{key}:{b}") == "1"
        post(server + "/api/jobs/pause", json.dumps({"job": job, "paused": False}).encode())
        assert not pausing.jobs_paused()[job]
    post(server + "/api/jobs/pause", json.dumps({"job": "uploads", "paused": True}).encode())
    assert config.PAUSE_FILE.exists() and json.loads(sync.status_body())["jobs_paused"]["uploads"]
    post(server + "/api/jobs/pause", json.dumps({"job": "copied", "paused": True}).encode())
    assert store.meta_get("copy_paused") == "1"
    pausing.pause_job("copied", False)
    assert post(server + "/api/jobs/pause", json.dumps({"job": "nope"}).encode())[0] == 400
