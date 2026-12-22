"""acquire/download/worker flow with fake slskd + MusicBrainz (no network)."""
import json
from pathlib import Path

import pytest

from slskd_mcp.config import Settings
from slskd_mcp.musicbrainz import Release, Track, TrackTarget
from slskd_mcp.service import Service
from slskd_mcp.slskd_client import SUCCEEDED

FX = Path(__file__).parent / "fixtures"
MB = json.loads((FX / "mb_resolved.json").read_text())


def _release(key):
    d = dict(MB[key]["release"])
    d["tracks"] = [Track(**t) for t in d["tracks"]]
    return Release(**d)


class FakeMB:
    def __init__(self, result):
        self.result = result

    async def resolve_album(self, *a, **k):
        return self.result

    async def resolve_track(self, *a, **k):
        return self.result

    async def aclose(self):
        pass


class FakeSlskd:
    def __init__(self, responses):
        self.responses = responses
        self.enqueued = []          # (username, files)
        self.transfers = {}         # username -> list of transfer dicts
        self.cancelled = []
        self.fail_enqueue_for = set()

    async def search(self, text, **k):
        return self.responses

    async def enqueue(self, username, files):
        from slskd_mcp.slskd_client import SlskdError
        if username in self.fail_enqueue_for:
            raise SlskdError("peer offline")
        self.enqueued.append((username, files))
        self.transfers[username] = [
            {"id": f"t{i}", "filename": f["filename"], "state": "Queued, Remotely",
             "bytesTransferred": 0, "size": f["size"]} for i, f in enumerate(files)]

    async def user_downloads(self, username):
        return self.transfers.get(username, [])

    async def cancel(self, username, tid, remove=False):
        self.cancelled.append((username, tid))

    async def aclose(self):
        pass


def make(tmp_path, responses, mb_result):
    s = Settings(slskd_url="http://x", slskd_api_key="k", music_dir=None, data_dir=tmp_path,
                 mcp_token="t")
    slskd = FakeSlskd(responses)
    return Service(s, slskd=slskd, mb=FakeMB(mb_result)), slskd


def rainbows_responses():
    return json.loads((FX / "radiohead_in_rainbows.json").read_text())["responses"]


async def test_auto_downloads_exact_lossless(tmp_path):
    svc, slskd = make(tmp_path, rainbows_responses(),
                      {"status": "resolved", "release": _release("In Rainbows")})
    out = await svc.acquire(artist="Radiohead", album="In Rainbows")
    assert out["status"] == "downloading"
    assert len(slskd.enqueued) == 1 and len(slskd.enqueued[0][1]) == 10
    audit = (tmp_path / "audit.log").read_text().splitlines()
    assert json.loads(audit[0])["action"] == "enqueue"


async def test_asks_when_only_lossy(tmp_path):
    lossy = [{**r, "files": [f for f in r["files"] if f["filename"].lower().endswith(".mp3")]}
             for r in rainbows_responses()]
    svc, slskd = make(tmp_path, lossy, {"status": "resolved", "release": _release("In Rainbows")})
    out = await svc.acquire(artist="Radiohead", album="In Rainbows")
    assert out["status"] == "needs_decision" and out["reason"] == "no_lossless"
    assert not slskd.enqueued
    # the user approves the top option
    out2 = await svc.download(out["options"][0]["id"])
    assert out2["status"] == "downloading" and len(slskd.enqueued) == 1


async def test_allow_lossy_preapproval(tmp_path):
    lossy = [{**r, "files": [f for f in r["files"] if f["filename"].lower().endswith(".mp3")]}
             for r in rainbows_responses()]
    svc, slskd = make(tmp_path, lossy, {"status": "resolved", "release": _release("In Rainbows")})
    out = await svc.acquire(artist="Radiohead", album="In Rainbows", allow_lossy=True)
    assert out["status"] == "downloading"


async def test_ambiguous_returns_options_with_mbid(tmp_path):
    amb = {"status": "ambiguous", "reason": "several versions of this song exist",
           "options": [dict(o) for o in MB["Get Lucky"]["options"]]}
    svc, slskd = make(tmp_path, [], amb)
    out = await svc.acquire(artist="Daft Punk", track="Get Lucky")
    assert out["reason"] == "ambiguous_track"
    assert all(o["mbid"] for o in out["options"])
    assert not slskd.enqueued


async def test_worker_completes_and_falls_back(tmp_path):
    svc, slskd = make(tmp_path, rainbows_responses(),
                      {"status": "resolved", "release": _release("In Rainbows")})
    out = await svc.acquire(artist="Radiohead", album="In Rainbows")
    job = svc.store.get_job(out["job_id"])
    first_user = slskd.enqueued[0][0]

    # Peer rejects: worker should cancel and move to the next strong lossless candidate.
    for t in slskd.transfers[first_user]:
        t["state"] = "Completed, Rejected"
    await svc._tick(job)
    job = svc.store.get_job(out["job_id"])
    assert job["status"] == "downloading"
    assert len(slskd.enqueued) == 2
    assert slskd.enqueued[1] != slskd.enqueued[0]           # a different folder/peer
    assert len(slskd.cancelled) == 0                         # rejected transfers are already terminal
    assert job["state"]["failures"][0]["reason"].startswith("10 transfer(s) failed")

    # Second candidate succeeds.
    second_user = slskd.enqueued[1][0]
    for t in slskd.transfers[second_user]:
        t["state"] = SUCCEEDED
        t["bytesTransferred"] = t["size"]
    await svc._tick(job)
    job = svc.store.get_job(out["job_id"])
    assert job["status"] == "completed"          # verification skipped: no music dir here
    assert job["result"]["verified"] is None


async def test_handpicked_weak_never_falls_back_silently(tmp_path):
    # Every folder is missing "Reckoner", so every candidate is weak.
    incomplete = [{**r, "files": [f for f in r["files"] if "reckoner" not in f["filename"].lower()]}
                  for r in rainbows_responses()]
    svc, slskd = make(tmp_path, incomplete,
                      {"status": "resolved", "release": _release("In Rainbows")})
    out = await svc.acquire(artist="Radiohead", album="In Rainbows")
    assert out["status"] == "needs_decision" and out["reason"] == "weak_match"
    assert not slskd.enqueued
    weak = svc.store.job_candidates(out["job_id"])[0]
    assert not weak["strong"] and any("missing 1 track" in i for i in weak["issues"])
    await svc.download(weak["id"])
    for t in slskd.transfers[weak["username"]]:
        t["state"] = "Completed, Errored"
    await svc._tick(svc.store.get_job(out["job_id"]))
    job = svc.store.get_job(out["job_id"])
    assert job["status"] == "needs_decision" and job["reason"] == "fallback_exhausted"
    assert len(slskd.enqueued) == 1


async def test_slskd_down_is_not_a_stall(tmp_path):
    from slskd_mcp.slskd_client import SlskdError
    svc, slskd = make(tmp_path, rainbows_responses(),
                      {"status": "resolved", "release": _release("In Rainbows")})
    out = await svc.acquire(artist="Radiohead", album="In Rainbows")

    async def down(_u):
        raise SlskdError("unreachable")
    slskd.user_downloads = down
    await svc._tick(svc.store.get_job(out["job_id"]))
    job = svc.store.get_job(out["job_id"])
    assert job["status"] == "downloading" and "slskd_down" in job["state"]


async def test_skip_musicbrainz_never_auto_downloads(tmp_path):
    resp = json.loads((FX / "nirvana_slts.json").read_text())["responses"]
    svc, slskd = make(tmp_path, resp, {})
    out = await svc.acquire(artist="Nirvana", track="Smells Like Teen Spirit", skip_musicbrainz=True)
    assert out["status"] == "needs_decision"
    assert not slskd.enqueued
    assert all(not o["strong"] for o in out["options"])


def test_prefs_validation(tmp_path):
    svc, _ = make(tmp_path, [], {})
    assert svc.set_prefs({"excluded_keywords": "8-bit, lullaby"})["excluded_keywords"] == ["8-bit", "lullaby"]
    with pytest.raises(ValueError):
        svc.set_prefs({"nope": 1})


async def test_completed_download_is_verified_and_organized(tmp_path):
    from tests.test_organize import tagged_mp3
    music = tmp_path / "music"
    remote = "share\\Some User Stuff\\[FLAC 24]\\02 - Prism.mp3"
    resp = [{"username": "peer", "hasFreeUploadSlot": True, "queueLength": 0, "uploadSpeed": 1,
             "files": [{"filename": remote, "size": 1000, "length": 263, "bitRate": 320}]}]
    target = TrackTarget(artist="17歳とベルリンの壁", title="プリズム", length_s=None,
                         artist_aliases=["Seventeen Years Old and Berlin Wall"], title_aliases=["Prism"])
    s = Settings(slskd_url="http://x", slskd_api_key="k", music_dir=music, data_dir=tmp_path / "d",
                 mcp_token="t")
    slskd = FakeSlskd(resp)
    svc = Service(s, slskd=slskd, mb=FakeMB({"status": "resolved", "track": target}))
    svc.set_prefs({"organize": True})
    out = await svc.acquire(artist="Seventeen Years Old and Berlin Wall", track="Prism", allow_duplicate=True)
    assert out["status"] == "needs_decision"          # no reference duration -> asks
    await svc.download(out["options"][0]["id"])
    # slskd "downloads" it into <music>/<uploader's folder>/<file>
    tagged_mp3(music / "[FLAC 24]" / "02 - Prism.mp3", albumartist="Seventeen Years Old And Berlin Wall",
               album="Reflect", date="2017-04-05")
    for t in slskd.transfers["peer"]:
        t["state"], t["bytesTransferred"] = SUCCEEDED, 1000
    await svc._tick(svc.store.get_job(out["job_id"]))
    job = svc.store.get_job(out["job_id"])
    dest = music / "Seventeen Years Old And Berlin Wall" / "Reflect (2017)" / "02 - Prism.mp3"
    assert dest.exists() and not (music / "[FLAC 24]").exists()
    assert job["result"]["organize"]["organized"] and job["result"]["location"] == [str(dest.parent)]


async def test_incomplete_search_is_an_error_not_no_results(tmp_path):
    from slskd_mcp.slskd_client import SearchIncomplete
    svc, slskd = make(tmp_path, [], {"status": "resolved", "release": _release("In Rainbows")})

    async def never(text, **k):
        raise SearchIncomplete("search did not complete")
    slskd.search = never
    out = await svc.acquire(artist="Radiohead", album="In Rainbows")
    assert out["status"] == "error" and out["reason"] == "search_incomplete"
