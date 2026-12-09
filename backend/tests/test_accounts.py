"""Several Google accounts: a folder can be backed up to up to five accounts at once."""

import json

import pytest
from helpers import FakeClient

import config
import google_accounts
import schedule
import settings
import store
import sync
import uploader

SECOND = "androidId=abc&app=com.google.android.apps.photos&Email=two%40example.com&lang=en_US&Token=y"


def auth_for(n):
    return f"androidId=abc&app=com.google.android.apps.photos&Email=a{n}%40example.com&lang=en_US&Token=z"


@pytest.fixture
def two(media):
    store.q("DELETE FROM copies")
    google_accounts.save_account(SECOND)
    yield ["test@example.com", "two@example.com"]
    store.q("DELETE FROM copies")


def test_folder_to_several_accounts(two):
    settings.update_settings({"folders": {"Photos": two, "Videos": ["test@example.com"]}})
    assert google_accounts.folder_targets()["Photos"] == two
    assert google_accounts.folder_map()["Photos"] == "test@example.com"  # the first is the main account
    todo = uploader.scan()
    main = [t for t in todo if len(t) == 4]
    copies = [t for t in todo if len(t) == 5]
    assert {t[3] for t in main} == {"test@example.com"} and len(main) == 3
    assert {t[3] for t in copies} == {"two@example.com"} and len(copies) == 2  # the two photos only
    assert main == todo[: len(main)]  # main backups go first


def test_copies_are_recorded_per_account(two):
    settings.update_settings({"folders": {"Photos": two}})
    todo = uploader.scan()
    ok = FakeClient({"a.jpg": "uploading", "b.HEIC": "skipped"})
    uploader.upload_all(ok, [t for t in todo if t[3] == "test@example.com"], "test@example.com")
    uploader.upload_all(ok, [t for t in todo if t[3] == "two@example.com"], "two@example.com")
    assert (
        store.q("SELECT COUNT(*) FROM copies WHERE account='two@example.com' AND status IN ('uploaded','exists')")[0][0]
        == 2
    )
    assert uploader.scan() == []  # everything is in both accounts
    f = store.state["folders"]["Photos"]
    assert f["accounts"] == two and f["copies"]["two@example.com"] == 2
    s = json.loads(sync.status_body())
    assert s["copies"]["two@example.com"]["done"] == 2 and s["max_accounts"] == 5


def test_failed_copy_is_retried_alone(two):
    settings.update_settings({"folders": {"Photos": two}})
    todo = uploader.scan()
    uploader.upload_all(FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading"}), [t for t in todo if len(t) == 4])
    uploader.upload_all(FakeClient({"a.jpg": KeyError("bad"), "b.HEIC": "uploading"}), [t for t in todo if len(t) == 5])
    again = uploader.scan()
    assert [(t[0].rsplit("/", 1)[-1], t[3]) for t in again] == [("a.jpg", "two@example.com")]


def test_old_single_account_settings_still_work(two):
    store.meta_set("settings", json.dumps({**settings.get_settings(), "folders": {"Photos": "two@example.com"}}))
    assert google_accounts.folder_targets()["Photos"] == ["two@example.com"]


def test_at_most_five_accounts(media):
    for f in config.ACCOUNTS_DIR.glob("*.auth"):
        f.unlink()
    store.meta_set("account_order", "[]")
    for n in range(5):
        assert google_accounts.save_account(auth_for(n))
    with pytest.raises(ValueError, match="Up to 5"):
        google_accounts.save_account(auth_for(9))
    assert google_accounts.save_account(auth_for(0))  # replacing a login is always fine
    settings.update_settings({"folders": {"Photos": [f"a{n}@example.com" for n in range(5)] + ["extra@example.com"]}})
    assert len(settings.get_settings()["folders"]["Photos"]) == 5


def test_accounts_upload_side_by_side(two, monkeypatch):
    """Each account uploads on its own threads at the same time; the same file can go to two
    accounts at once without one hiding the other, and the copies count down as they finish."""
    import threading

    settings.update_settings({"folders": {"Photos": two}, "upload_workers": 1})
    together = threading.Barrier(2, timeout=5)
    seen = {}

    class Both(FakeClient):
        def _upload_file(self, file_path, *a, **k):
            if file_path.name == "a.jpg":
                together.wait()  # both accounts are sending a.jpg at this moment
                seen.setdefault("uploading", len(store.state["uploading"]))
                seen.setdefault("lanes", uploader.uploading_lanes())
                together.wait()
            return super()._upload_file(file_path, *a, **k)

    client = Both({"a.jpg": "uploading", "b.HEIC": "uploading"})
    monkeypatch.setattr(uploader, "_reclaim_client", lambda account: client)
    uploader.scan()
    assert store.state["copies_pending_by"] == {"two@example.com": 2}
    uploader.run_round()
    assert seen == {"uploading": 2, "lanes": 2}  # the speed limit is shared by the two
    lanes = store.state["lanes"]
    assert lanes["test@example.com"] == {"phase": "done", "done": 2, "total": 2, "copies": 0, "copies_done": 0}
    assert lanes["two@example.com"] == {"phase": "done", "done": 2, "total": 2, "copies": 2, "copies_done": 2}
    assert store.state["done"] == store.state["total"] == 4 and store.state["uploading"] == {}
    assert store.state["copies_pending"] == 0 and store.state["folders"]["Photos"]["copies"]["two@example.com"] == 2
    s = json.loads(sync.status_body())
    assert s["lanes"]["two@example.com"]["copies_done"] == 2 and s["copies_pending"] == 0
    assert s["copies_pending_by"] == {}


def test_one_account_trouble_does_not_stop_another(two, monkeypatch):
    settings.update_settings({"folders": {"Photos": two}})
    ok = FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading"})

    def client(account):
        if account == "two@example.com":
            raise RuntimeError("no login")
        return ok

    monkeypatch.setattr(uploader, "_reclaim_client", client)
    uploader.run_round()
    assert store.state["lanes"]["test@example.com"]["phase"] == "done"
    assert store.state["lanes"]["two@example.com"]["phase"] == "stopped"
    assert store.q("SELECT COUNT(*) FROM files WHERE status='uploaded'")[0][0] == 2


def test_shared_speed_limit_follows_the_accounts(monkeypatch):
    slept = []
    clock = iter([100.0, 100.5, 101.0])
    monkeypatch.setattr(sync.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(sync.time, "sleep", slept.append)
    share = [8.0]
    t = schedule.Throttle(lambda: share[0])
    t(0)
    t(500_000)  # 0.5 MB at 1 MB/s by 100.5: on time
    share[0] = 4.0  # a second account started: half the rate from here
    t(1_000_000)  # 0.5 MB more at 0.5 MB/s is due at 101.5; it is 101.0
    assert slept == [pytest.approx(0.5)]


def test_failed_copy_stays_pending(two, monkeypatch):
    """A copy that fails is still owed. The count must not drop to zero until it actually lands."""
    settings.update_settings({"folders": {"Photos": two}, "upload_workers": 1})
    monkeypatch.setattr(
        uploader, "_reclaim_client", lambda account: FakeClient({"a.jpg": "uploading", "b.HEIC": KeyError("bad")})
    )
    uploader.run_round()
    assert store.state["copies_pending"] == 1
    assert store.state["copies_pending_by"] == {"two@example.com": 1}


def test_folder_report_skips_snap_holds_for_extra_accounts(two):
    settings.update_settings({"folders": {"Photos": two}})
    uploader.scan()
    name = store.state["index"][0][0]
    store.state["skip_copy"].add((name, "two@example.com"))
    photos = {c["name"]: c for c in sync.folder_report("", "folders", 30)["children"]}["Photos"]
    extra = next(a for a in photos["accounts"] if not a["main"])
    main = next(a for a in photos["accounts"] if a["main"])
    assert extra["files"] == photos["files"] - 1
    assert main["files"] == photos["files"]


def test_folder_report_shows_each_account(two):
    settings.update_settings({"folders": {"Photos": two}})
    todo = uploader.scan()
    uploader.upload_all(FakeClient({"a.jpg": "uploading", "b.HEIC": KeyError("bad")}), [t for t in todo if len(t) == 4])
    uploader.upload_all(FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading"}), [t for t in todo if len(t) == 5])
    uploader.scan()
    photos = {c["name"]: c for c in sync.folder_report("", "folders", 30)["children"]}["Photos"]
    assert photos["accounts"] == [
        {"account": "test@example.com", "main": True, "files": 2, "done": 1,
         "uploaded": 1, "exists": 0, "failed": 1, "waiting": 0},
        {"account": "two@example.com", "main": False, "files": 2, "done": 2,
         "uploaded": 2, "exists": 0, "failed": 0, "waiting": 0},
    ]  # fmt: skip
    assert photos["failed"] == 1 and photos["synced"] == 1  # failed is not counted as waiting
    assert sync.folder_report("", "folders", 30)["total"]["failed"] == 1


def test_each_account_splits_uploaded_and_already_in_google(two):
    """Per account: sent by GP Sync, found already in Google, still to send, failed."""
    settings.update_settings({"folders": {"Photos": two}})
    todo = uploader.scan()
    uploader.upload_all(FakeClient({"a.jpg": "skipped", "b.HEIC": "uploading"}), [t for t in todo if len(t) == 4])
    uploader.upload_all(FakeClient({"a.jpg": "skipped"}), [t for t in todo if len(t) == 5 and t[0].endswith("a.jpg")])
    uploader.scan()
    r = sync.folder_report("", "folders", 30)
    accs = {a["account"]: a for a in r["total"]["accounts"]}
    main, extra = accs["test@example.com"], accs["two@example.com"]
    assert (main["uploaded"], main["exists"], main["waiting"], main["failed"]) == (1, 1, 0, 0)
    assert (extra["uploaded"], extra["exists"], extra["waiting"], extra["failed"]) == (0, 1, 1, 0)
    assert main["per_hour"] == 2 and extra["per_hour"] == 1  # done in the last hour: the pace
    # Children carry the split too, but no pace (that is per account, not per folder).
    photos = {c["name"]: c for c in r["children"]}["Photos"]
    assert "per_hour" not in photos["accounts"][0] and photos["accounts"][1]["exists"] == 1


def test_a_copy_that_gave_up_counts_as_failed_not_waiting(two):
    settings.update_settings({"folders": {"Photos": two}})
    todo = uploader.scan()
    uploader.upload_all(FakeClient({"a.jpg": "uploading", "b.HEIC": "uploading"}), [t for t in todo if len(t) == 4])
    uploader.upload_all(FakeClient({"a.jpg": "uploading", "b.HEIC": KeyError("bad")}), [t for t in todo if len(t) == 5])
    store.q("UPDATE copies SET attempts=? WHERE account='two@example.com' AND status='failed'", (config.MAX_ATTEMPTS,))
    uploader.scan()
    extra = next(a for a in sync.folder_report("", "folders", 30)["total"]["accounts"] if not a["main"])
    assert (extra["files"], extra["done"], extra["failed"], extra["waiting"]) == (1, 1, 1, 0)


def test_folder_files_for_one_account(two):
    settings.update_settings({"folders": {"Photos": two, "Videos": ["test@example.com"]}})
    todo = uploader.scan()
    uploader.upload_all(FakeClient({"a.jpg": "skipped", "b.HEIC": "uploading"}), [t for t in todo if len(t) == 4])
    uploader.scan()
    # The second account only gets Photos, and nothing is in it yet.
    r = sync.folder_files("", account="two@example.com")
    assert r["counts"]["all"] == 2 and r["counts"]["waiting"] == 2 and r["counts"]["uploaded"] == 0
    assert {i["state"] for i in r["items"]} == {"waiting"}
    main = sync.folder_files("Photos", account="test@example.com")
    assert (main["counts"]["exists"], main["counts"]["uploaded"]) == (1, 1)
    only = sync.folder_files("Photos", status="exists", account="test@example.com")
    assert [i["name"].rsplit("/", 1)[-1] for i in only["items"]] == ["a.jpg"]
    assert sync.folder_files("", account="")["counts"].get("uploaded") is None  # unchanged without one
