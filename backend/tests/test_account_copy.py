"""Copying one Google account to another: only what the other lacks, original files, nothing deleted."""

import json
import urllib.error
import urllib.request

import pytest
import requests
from gpmc.db import Storage
from test_free_storage import DATA, FakeClient, FakeResponse, b64, item

import google_accounts
import google_library
import pausing
import reclaim
import store
import sync

SRC, DST = "test@example.com", "second@example.com"
SECOND_AUTH = "androidId=def&app=com.google.android.apps.photos&Email=second%40example.com&lang=en_US&Token=y"


class SkippingClient(FakeClient):
    """The other account already has the file: Google skips the upload."""

    def _upload_file(self, path, digest, bar, force_upload, use_quota, saver, progress_callback=None):
        progress_callback({"phase": "skipped"})
        return {str(path): "OLD"}


@pytest.fixture
def libs(tmp_path, monkeypatch, media):
    google_accounts.save_account(SECOND_AUTH)
    monkeypatch.setattr(google_library, "GPMC_HOME", tmp_path / "gpmc")
    monkeypatch.setattr(reclaim, "COPY_DIR", tmp_path / "copy")
    reclaim.copy_state.clear()
    store.q("DELETE FROM copyjobs")
    store.meta_set("copy_paused", "0")
    dbs = {}
    for acc, items in (
        (SRC, [
            item("NEW", is_favorite=True, caption="Goa"),  # 2023
            item("NEW-AGAIN"),  # the same file a second time
            item("SHARED", data=b"both"),
            item("OLD", data=b"old photo", utc_timestamp=1_500_000_000_000),  # 2017
            item("CLIP", data=b"clip", type=2),
            item("PARTNER", data=b"partner", origin="partner"),
        ]),
        (DST, [item("THERE", data=b"both")]),
    ):  # fmt: skip
        db = google_library._library_db(acc)
        db.parent.mkdir(parents=True)
        with Storage(db) as st:
            st.update(items)
        dbs[acc] = db
    monkeypatch.setattr("requests.get", lambda url, **kw: FakeResponse(DATA if "NEW" in url else b"tampered"))
    return dbs


def clients(libs, dst_cls=FakeClient, quota=0):
    made = {SRC: FakeClient(libs[SRC], set()), DST: dst_cls(libs[DST], set(), new_quota=quota)}
    return made, made.get


def test_report_counts_what_is_missing(libs):
    r = reclaim.copy_report(SRC, DST)
    assert r["src_total"] == 5 and r["in_dst"] == 1  # the partner's item isn't ours to copy
    assert r["todo"]["photo"]["count"] == 2 and r["todo"]["video"]["count"] == 1
    dups = r["duplicates"]
    assert dups["count"] == 2 and {d["key"] for d in dups["items"]} >= {"SHARED"}
    assert any("twice" in d["error"] for d in dups["items"])
    assert r["years"] == {2017: 1, 2023: 2}


def test_filters_and_copy(libs):
    assert reclaim.copy_start(SRC, DST, ["photo"], 2020, None) == {"queued": 1}  # only NEW
    assert reclaim.copy_start(SRC, DST, ["photo"], 2020, None) == {"queued": 0}  # not twice
    made, get = clients(libs)
    assert reclaim.copy_step(get)
    dst = made[DST]
    assert [(data, quota) for data, quota, *_ in dst.uploads] == [(DATA, False)]  # free upload
    assert ("favorite", b64(DATA), True) in dst.api.calls and ("caption", b64(DATA), "Goa") in dst.api.calls
    assert store.q("SELECT state, new_key FROM copyjobs WHERE media_key='NEW'")[0] == ("copied", "NEW")
    assert not (reclaim.COPY_DIR / "NEW").exists()  # the temporary file is gone
    assert made[SRC].uploads == []  # nothing changes in the account copied from

    assert not reclaim.copy_step(get)  # list done
    assert reclaim.check_step(DST, get, force=True)  # the checker confirms the copy is free
    assert store.q("SELECT state FROM copyjobs WHERE media_key='NEW'")[0][0] == "done"
    r = reclaim.copy_report(SRC, DST)
    assert r["jobs"]["verified"] == 1 and r["todo"]["photo"]["count"] == 1


def test_already_there_is_skipped(libs):
    reclaim.copy_start(SRC, DST, ["photo"], 2020, None)
    _, get = clients(libs, SkippingClient)
    reclaim.copy_step(get)
    assert store.q("SELECT state FROM copyjobs WHERE src=?", (SRC,)) == [("exists",)]
    dups = reclaim.copy_report(SRC, DST)["duplicates"]
    assert dups["count"] == 3  # in the other account, twice in this one, and found while uploading


def test_pauses_when_copies_count(libs):
    reclaim.copy_start(SRC, DST, ["photo"], 2020, None)
    _, get = clients(libs, quota=99)
    reclaim.copy_step(get)
    reclaim.check_step(DST, get, force=True)
    assert store.q("SELECT state FROM copyjobs WHERE media_key='NEW'")[0][0] == "counts"
    assert reclaim.copy_report(SRC, DST)["paused"]
    with pytest.raises(ValueError, match="counted"):
        reclaim.copy_start(SRC, DST, keys=["CLIP"])
    assert store.meta_get("copy_paused") == "1"


def test_wrong_download_fails_and_outage_waits(libs, monkeypatch):
    reclaim.copy_start(SRC, DST, ["photo"], None, 2018)  # OLD: served tampered
    _, get = clients(libs)
    reclaim.copy_step(get)
    state, error = store.q("SELECT state, error FROM copyjobs WHERE media_key='OLD'")[0]
    assert state == "failed" and "changed copy" in error
    assert reclaim.copy_retry(SRC, DST) == {"queued": 1}

    def offline(url, **kw):
        raise requests.ConnectionError("offline")

    monkeypatch.setattr("requests.get", offline)
    assert not reclaim.copy_step(get)
    assert store.q("SELECT state FROM copyjobs WHERE media_key='OLD'")[0][0] == "queued"
    assert "No connection" in reclaim.copy_report(SRC, DST)["error"]
    assert reclaim.copy_stop(SRC, DST) == {"removed": 1}


def test_copy_api(libs, server):
    with urllib.request.urlopen(f"{server}/api/copy?src={SRC}&dst={DST}") as r:
        assert json.load(r)["in_dst"] == 1
    bad = urllib.request.Request(f"{server}/api/copy/start", json.dumps({"src": SRC, "dst": SRC}).encode())
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(bad)


def test_copied_items_are_not_duplicates(libs):
    reclaim.copy_start(SRC, DST, ["photo"], 2020, None)
    _, get = clients(libs)
    reclaim.copy_step(get)
    # The other account now has the copy (as after reading its library again).
    with Storage(libs[DST]) as st:
        st.update([item("COPY-OF-NEW")])
    r = reclaim.copy_report(SRC, DST)
    assert r["duplicates"]["count"] == 2  # SHARED and NEW-AGAIN, not the copy we made
    assert r["jobs"]["copied"] == 1


def test_removed_account_pauses_instead_of_failing(libs):
    reclaim.copy_start(SRC, DST, ["photo", "video"])
    google_accounts.remove_account(DST)
    _, get = clients(libs)
    assert not reclaim.copy_step(get)
    r = store.q("SELECT state FROM copyjobs WHERE src=?", (SRC,))
    assert {s for (s,) in r} == {"queued"}
    assert store.meta_get("copy_paused") == "1" and "no longer connected" in reclaim.copy_state[(SRC, DST)]["error"]


def test_failed_check_does_not_fail_the_copy(libs, monkeypatch):
    reclaim.copy_start(SRC, DST, ["photo"], 2020, None)
    made, get = clients(libs)

    def broken(show_progress=True):
        raise RuntimeError("database is locked")

    made[DST].update_cache = broken
    reclaim.check_state.clear()
    reclaim.copy_step(get)
    assert not reclaim.check_step(DST, get, force=True)
    assert store.q("SELECT state FROM copyjobs WHERE media_key='NEW'")[0][0] == "copied"
    st = reclaim.check_state[DST]
    assert st["wait"] == 2 * reclaim.CHECK_EVERY and "locked" in st["error"]  # waits longer before trying again


def test_year_filter_keeps_the_other_copy(libs):
    # NEW and NEW-AGAIN are the same file; only one is ever queued, whatever the filter.
    assert reclaim.copy_start(SRC, DST, ["photo"], 2020, None)["queued"] == 1
    assert reclaim.copy_start(SRC, DST, ["photo"], 2020, None)["queued"] == 0


def test_selecting_items_filters_and_preserves_duplicate_safety(libs):
    page = reclaim.copy_candidates(SRC, DST, limit=1)
    assert page["total"] == 3 and len(page["items"]) == 1
    assert reclaim.copy_candidates(SRC, DST, query="clip")["items"][0]["key"] == "CLIP"
    assert reclaim.copy_start(SRC, DST, keys=[]) == {"queued": 0}
    assert reclaim.copy_start(SRC, DST, keys=["CLIP", "SHARED", "PARTNER", "no-such-key"]) == {"queued": 1}
    assert store.q("SELECT media_key FROM copyjobs WHERE src=? AND dst=?", (SRC, DST)) == [("CLIP",)]
    assert reclaim.copy_start(SRC, DST, keys=["CLIP"]) == {"queued": 0}
    with pytest.raises(ValueError):
        reclaim.copy_start(SRC, DST, keys="CLIP")


def test_start_does_not_override_manual_pause(libs):
    store.meta_set("copy_paused", "1")
    assert reclaim.copy_start(SRC, DST, keys=["CLIP"]) == {"queued": 1}
    assert store.meta_get("copy_paused") == "1"


def test_copy_requires_both_read_libraries(libs, tmp_path, monkeypatch):
    monkeypatch.setattr(google_library, "GPMC_HOME", tmp_path / "empty")
    with pytest.raises(ValueError, match="library"):
        reclaim.copy_start(SRC, DST, keys=["CLIP"])
    with pytest.raises(ValueError, match="libraries"):
        reclaim.copy_candidates(SRC, DST)


def test_copy_candidates_api(libs, server):
    with urllib.request.urlopen(f"{server}/api/copy/items?src={SRC}&dst={DST}&q=clip") as r:
        result = json.load(r)
        assert result["total"] == 1 and result["items"][0]["key"] == "CLIP"
    body = json.dumps({"src": SRC, "dst": DST, "keys": [], "kinds": ["photo", "video"]}).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{server}/api/copy/start", body)) as r:
        assert json.load(r)["queued"] == 0


def test_copy_keeps_googles_date(libs):
    reclaim.copy_start(SRC, DST, ["photo"], 2020, None)
    made, get = clients(libs)
    reclaim.copy_step(get)
    assert made[DST].uploads[0][3] == 1_700_000_000  # the date Google showed in the source account


def test_several_items_are_copied_at_once_and_timed(libs, monkeypatch):
    # Each download holds 512 MB of headroom: four at once need ~2 GB free, more than some test
    # machines' temp folders have. Disk space is not what this test is about.
    monkeypatch.setattr(sync.shutil, "disk_usage", lambda p: sync.shutil._ntuple_diskusage(10**13, 0, 10**13))
    monkeypatch.setattr("requests.get", lambda url, **kw: FakeResponse({"CLIP": b"clip", "OLD": b"old photo"}.get(
        url.rsplit("/", 1)[-1], DATA)))  # fmt: skip
    reclaim.copy_start(SRC, DST, ["photo", "video"], None, None)
    _made, get = clients(libs)
    assert reclaim.copy_step(get)  # one step starts up to "Items at once" (4) copies together
    states = dict(store.q("SELECT media_key, state FROM copyjobs"))
    assert list(states.values()).count("copied") == 3, states
    jobs = reclaim.copy_report(SRC, DST)["jobs"]
    assert jobs["timed"] == 3 and jobs["seconds"] >= 0 and jobs["timed_bytes"] > 0
    assert reclaim.copy_state[(SRC, DST)]["jobs"] == {}  # nothing left marked as running


def test_copy_uses_the_file_on_this_server(libs, tmp_path, monkeypatch):
    from test_free_storage import DATA as SAME
    from test_free_storage import _on_this_server

    _on_this_server(tmp_path, SAME)

    def no_download(url, **kw):
        raise AssertionError("downloaded from Google although the file is here")

    monkeypatch.setattr("requests.get", no_download)
    reclaim.copy_start(SRC, DST, ["photo"], 2020, None)
    made, get = clients(libs)
    reclaim.copy_step(get)
    assert store.q("SELECT state FROM copyjobs WHERE media_key='NEW'")[0][0] == "copied"
    assert made[DST].uploads[0][0] == SAME


# ---- keep two accounts in sync


@pytest.fixture
def mirrors(libs):
    store.q("DELETE FROM mirrors")
    yield libs
    store.q("DELETE FROM mirrors")


def mirror_clients(libs):
    """Clients whose library reads change nothing (the fake would otherwise add an item)."""
    made, get = clients(libs)
    for c in made.values():
        c.update_cache = lambda show_progress=True: None
    return made, get


def test_keep_in_sync_queues_what_is_missing(mirrors):
    assert reclaim.mirror_set(SRC, DST, "one") == {"mode": "one"}
    assert reclaim.mirror_get(DST, SRC) == "reverse"
    _, get = mirror_clients(mirrors)
    assert reclaim.mirror_step(get)  # turned on: compared straight away
    queued = {k for (k,) in store.q("SELECT media_key FROM copyjobs WHERE src=? AND dst=?", (SRC, DST))}
    assert queued == {"NEW", "OLD", "CLIP"}  # not SHARED (already there), NEW-AGAIN (twice) or the partner's
    info = reclaim.copy_report(SRC, DST)["mirror"]
    assert info["mode"] == "one" and info["queued"] == 3 and info["next_run"] > info["last_run"]
    assert not reclaim.mirror_step(get)  # not due again for an hour


def test_both_ways_never_copies_a_copy_back(mirrors):
    reclaim.mirror_set(SRC, DST, "both")
    _, get = mirror_clients(mirrors)
    reclaim.mirror_step(get)
    store.q("DELETE FROM copyjobs WHERE src=? AND media_key != 'NEW'", (SRC,))
    reclaim.copy_step(get)  # NEW is copied; the destination calls the new item "NEW" too (the fake)
    # Google lists the copy in DST under another checksum (its edited copy): it must not come back.
    with Storage(mirrors[DST]) as st:
        st.update([item("COPIED-IN", data=b"edited copy")])
    store.q("UPDATE copyjobs SET new_key='COPIED-IN' WHERE src=? AND media_key='NEW'", (SRC,))
    store.q("UPDATE mirrors SET last_run=0")
    reclaim.mirror_step(get)
    back = {k for (k,) in store.q("SELECT media_key FROM copyjobs WHERE src=? AND dst=?", (DST, SRC))}
    assert "COPIED-IN" not in back
    assert "THERE" not in back  # in both accounts already (same checksum as SHARED)


def test_keep_in_sync_off_and_paused(mirrors):
    reclaim.mirror_set(SRC, DST, "both")
    assert reclaim.mirror_set(SRC, DST, "off") == {"mode": "off"}
    assert store.q("SELECT COUNT(*) FROM mirrors")[0][0] == 0
    reclaim.mirror_set(SRC, DST, "one")
    store.meta_set("copy_paused", "1")
    _, get = mirror_clients(mirrors)
    assert not reclaim.mirror_step(get)  # nothing is compared while copying is paused
    with pytest.raises(ValueError):
        reclaim.mirror_set(SRC, DST, "sideways")


def test_pause_everything_holds_copies_and_keep_in_sync(mirrors):
    reclaim.mirror_set(SRC, DST, "one")
    _, get = mirror_clients(mirrors)
    pausing.pause_all(True)
    try:
        assert not reclaim.mirror_step(get)
        assert not reclaim.copy_step(get)
    finally:
        pausing.pause_all(False)
    assert reclaim.mirror_step(get)


def test_keep_in_sync_waits_when_google_is_down(mirrors):
    reclaim.mirror_set(SRC, DST, "one")
    made, get = mirror_clients(mirrors)

    def down(show_progress=True):
        raise requests.ConnectionError("offline")

    made[SRC].update_cache = down
    reclaim.mirror_step(get)
    info = reclaim.mirror_info(SRC, DST)
    assert info["error"] and store.q("SELECT COUNT(*) FROM copyjobs")[0][0] == 0
    assert info["next_run"] - sync.time.time() < reclaim.MIRROR_EVERY / 2  # tried again sooner


def test_removing_an_account_stops_keeping_it_in_sync(mirrors):
    reclaim.mirror_set(SRC, DST, "both")
    google_accounts.remove_account(DST)
    assert store.q("SELECT COUNT(*) FROM mirrors")[0][0] == 0


def test_mirror_api(mirrors, server):
    body = json.dumps({"src": SRC, "dst": DST, "mode": "both"}).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{server}/api/copy/mirror", body)) as r:
        assert json.load(r) == {"mode": "both"}
    bad = json.dumps({"src": SRC, "dst": DST, "mode": "x"}).encode()
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(urllib.request.Request(f"{server}/api/copy/mirror", bad))
