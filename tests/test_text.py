import pytest

from slskd_mcp.text import has_variant_marker, norm, track_stem


@pytest.mark.parametrize("name,expected", [
    ("01 - 15 Step.flac", "15 step"),          # "01 - 15" must not be read as disc 1 track 15
    ("1-01 15 Step.mp3", "15 step"),
    ("01. 15 Step.flac", "15 step"),
    ("Radiohead - In Rainbows - 01 - 15 Step.flac", "15 step"),
    ("cd2-03 Nude.flac", "nude"),
    ("A1 - Wildlife Analysis.flac", "wildlife analysis"),
    ("03 - Radiohead - Nude.mp3", "nude"),
    ("07 Reckoner.flac", "reckoner"),
])
def test_track_stem(name, expected):
    assert track_stem(name, "Radiohead", "In Rainbows") == expected


def test_norm():
    assert norm("Beyoncé & Jay-Z’s “Song”") == "beyonce and jay zs song"


def test_variant_markers():
    assert has_variant_marker("Nude (Live at the Basement)", "Nude")
    assert not has_variant_marker("Nude (Live)", "Nude live")
    assert not has_variant_marker("Mixed Up", "Mixed Up")          # word boundary, not substring
    # edits are versions, not exclusions, when edits_count=False
    assert has_variant_marker("Get Lucky (Radio Edit)", "Get Lucky")
    assert not has_variant_marker("Get Lucky (Radio Edit)", "Get Lucky", edits_count=False)


@pytest.mark.parametrize("name", [
    "214-axwell_and_shapov-belong_(original).flac",      # scene style
    "104_axwell_and_shapov_-_belong.mp3",
    "Axwell, Shapov - Belong.mp3",                        # ',' instead of '&'
    "Axwell & Shapov - Belong (Original Mix).mp3",        # neutral tag
    "104-axwell_and_shapov-belong-proper.flac",           # trailing scene tag
])
def test_track_stem_artist_spellings(name):
    assert track_stem(name, "Axwell & Shapov") == "belong"


def test_search_text_drops_connectors():
    from slskd_mcp.text import search_text
    assert search_text("Axwell & Shapov Belong") == "axwell shapov belong"
