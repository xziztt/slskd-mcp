"""Matcher behaviour on real slskd search responses (usernames and share paths scrubbed)."""
import json
from pathlib import Path

import pytest

from slskd_mcp.matcher import Prefs, album_candidates, is_auto_ok, track_candidates
from slskd_mcp.musicbrainz import Release, Track, TrackTarget
from slskd_mcp.quality import TIER_HIGH, TIER_HIRES, TIER_LOSSLESS, file_quality

FX = Path(__file__).parent / "fixtures"
MB = json.loads((FX / "mb_resolved.json").read_text())


def responses(name):
    return json.loads((FX / f"{name}.json").read_text())["responses"]


def release(key):
    d = dict(MB[key]["release"])
    d["tracks"] = [Track(**t) for t in d["tracks"]]
    return Release(**d)


@pytest.fixture(scope="module")
def in_rainbows():
    return album_candidates(responses("radiohead_in_rainbows"), release("In Rainbows"), Prefs())


@pytest.fixture(scope="module")
def mhtrtc():
    return album_candidates(responses("boc_mhtrtc"),
                            release("Music Has the Right to Children"), Prefs())


def test_album_top_pick_is_exact_lossless(in_rainbows):
    best = in_rainbows[0]
    assert is_auto_ok(best)
    assert best.matched == best.expected == 10
    assert not best.issues


def test_album_prefers_digital_over_vinyl_at_same_quality(in_rainbows):
    assert not in_rainbows[0].vinyl
    assert any(c.vinyl and c.strong for c in in_rainbows), "fixture should contain a vinyl rip"


def test_album_max_quality_wins(in_rainbows):
    strong_lossless = [c for c in in_rainbows if is_auto_ok(c) and not c.vinyl]
    assert in_rainbows[0].tier == max(c.tier for c in strong_lossless)
    assert in_rainbows[0].fidelity == max(c.fidelity for c in strong_lossless if c.tier == in_rainbows[0].tier)


def test_album_rejects_extra_tracks_and_duration_mismatch(mhtrtc):
    weak = [c for c in mhtrtc if not c.strong]
    assert any("extra audio file" in i for c in weak for i in c.issues)   # bonus "Happy Cycling"
    assert any("duration mismatch" in i for c in weak for i in c.issues)  # vinyl/other masters
    for c in mhtrtc:
        if c.strong:
            assert c.matched == 17 and not c.issues


def test_strong_candidates_never_have_issues(in_rainbows, mhtrtc):
    for c in in_rainbows + mhtrtc:
        assert c.strong == (not c.issues)


def test_track_standard_version():
    t = TrackTarget(**MB["Smells Like Teen Spirit"]["track"])
    cands = track_candidates(responses("nirvana_slts"), t, Prefs())
    best = cands[0]
    assert is_auto_ok(best)
    assert abs(best.files[0]["length"] - t.length_s) <= 3
    # live versions are present in the results but never strong
    assert any("variant markers" in i for c in cands for i in c.issues)


def test_track_radio_edit_rejects_album_version():
    opts = MB["Get Lucky"]["options"]
    edit = next(o for o in opts if o["label"] == "radio edit")
    t = TrackTarget(artist="Daft Punk", title="Get Lucky", length_s=edit["length_s"], version="radio edit")
    cands = track_candidates(responses("daft_punk_get_lucky"), t, Prefs())
    for c in cands:
        if c.strong:
            assert abs(c.files[0]["length"] - edit["length_s"]) <= 3
    # the 6-minute album version is the most common file, and must not be strong
    assert sum(1 for c in cands if not c.strong and any("duration" in i for i in c.issues)) > 50


def test_quality_tiers():
    assert file_quality({"filename": "a.flac", "bitDepth": 24, "sampleRate": 96000}).tier == TIER_HIRES
    assert file_quality({"filename": "a.flac", "bitDepth": 16, "sampleRate": 44100}).tier == TIER_LOSSLESS
    assert file_quality({"filename": "a.flac"}).tier == TIER_LOSSLESS           # depth unknown
    assert file_quality({"filename": "a.mp3", "bitRate": 320}).tier == TIER_HIGH
    assert file_quality({"filename": "a.m4a", "bitRate": 256}).tier == TIER_HIGH  # AAC
    assert file_quality({"filename": "a.m4a", "bitDepth": 16}).tier == TIER_LOSSLESS  # ALAC
