import os
from pathlib import Path

import pytest

from slskd_mcp.organize import organize, render, safe


def touch(p: Path, data: bytes = b"x") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def tagged_mp3(p: Path, **tags) -> Path:
    """A file mutagen reads as MP3 with ID3 tags (one silent MPEG frame)."""
    from mutagen.easyid3 import EasyID3
    frame = bytes.fromhex("fffb9064") + b"\x00" * 413  # MPEG-1 L3 128k 44.1k frame
    touch(p, frame * 20)
    t = EasyID3()
    for k, v in tags.items():
        t[k] = v
    t.save(p)
    return p


FB = {"artist": "Fallback Artist", "album": "Fallback Album", "year": 2001}


def test_render_drops_empty_year_and_sanitises():
    assert render("{artist}/{album} ({year})", {"artist": "AC/DC", "album": "Back: In Black?", "year": ""}) \
        == ["AC_DC", "Back_ In Black_"]
    assert safe("trailing dots...") == "trailing dots"


def test_moves_using_tags_and_removes_empty_source(tmp_path):
    src = tagged_mp3(tmp_path / "[FLAC 24]" / "02 - Prism.mp3", albumartist="Seventeen Years Old And Berlin Wall",
                     artist="Seventeen Years Old And Berlin Wall", album="Reflect", date="2017-04-05")
    out = organize(tmp_path, [str(src)], FB)
    dest = tmp_path / "Seventeen Years Old And Berlin Wall" / "Reflect (2017)" / "02 - Prism.mp3"
    assert out["organized"] and dest.exists() and not src.exists()
    assert "[FLAC 24]" in out["removed_empty_folders"]


def test_untagged_uses_fallback(tmp_path):
    src = touch(tmp_path / "dl" / "01 - Song.flac")
    out = organize(tmp_path, [str(src)], FB)
    assert (tmp_path / "Fallback Artist" / "Fallback Album (2001)" / "01 - Song.flac").exists(), out


def test_never_overwrites_existing_files(tmp_path):
    existing = touch(tmp_path / "Fallback Artist" / "Fallback Album (2001)" / "01 - Song.flac", b"old")
    src = touch(tmp_path / "dl" / "01 - Song.flac", b"new")
    out = organize(tmp_path, [str(src)], FB)
    assert existing.read_bytes() == b"old"
    assert (tmp_path / "Fallback Artist" / "Fallback Album (2001) (2)" / "01 - Song.flac").read_bytes() == b"new"
    assert out["organized"]


def test_leaves_unrelated_files_and_nonempty_folders(tmp_path):
    other = touch(tmp_path / "dl" / "someone-elses.flac")
    src = touch(tmp_path / "dl" / "01 - Song.flac")
    out = organize(tmp_path, [str(src)], FB)
    assert other.exists() and out["removed_empty_folders"] == []


def test_multi_disc_name_clash_gets_disc_prefix(tmp_path):
    a = tagged_mp3(tmp_path / "CD1" / "01 - Intro.mp3", album="Double", albumartist="X", discnumber="1")
    b = tagged_mp3(tmp_path / "CD2" / "01 - Intro.mp3", album="Double", albumartist="X", discnumber="2")
    out = organize(tmp_path, [str(a), str(b)], FB)
    folder = tmp_path / "X" / "Double (2001)"   # no date tag: year from MusicBrainz
    assert sorted(p.name for p in folder.iterdir()) == ["1-01 - Intro.mp3", "2-01 - Intro.mp3"], out


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
def test_read_only_music_dir_is_skipped(tmp_path):
    src = touch(tmp_path / "dl" / "01 - Song.flac")
    tmp_path.chmod(0o555)
    try:
        out = organize(tmp_path, [str(src)], FB)
    finally:
        tmp_path.chmod(0o755)
    assert out["organized"] is False and "read-only" in out["note"] and src.exists()


def test_template_validation(tmp_path):
    from slskd_mcp.config import Settings
    from slskd_mcp.service import Service
    svc = Service(Settings(slskd_url="http://x", slskd_api_key="k", music_dir=None,
                           data_dir=tmp_path, mcp_token="t"))
    assert svc.set_prefs({"organize": True, "folder_template": "{artist} - {album}"})["organize"] is True
    for bad in ("{genre}/{album}", "../{album}", "/abs/{album}"):
        with pytest.raises(ValueError):
            svc.set_prefs({"folder_template": bad})


def test_album_year_already_in_tag_is_not_doubled(tmp_path):
    src = tagged_mp3(tmp_path / "dl" / "01 - A.mp3", albumartist="X", album="Ibiza Annual 2013 (2013)",
                     date="2013")
    organize(tmp_path, [str(src)], FB)
    assert (tmp_path / "X" / "Ibiza Annual 2013 (2013)" / "01 - A.mp3").exists()
    assert not (tmp_path / "X" / "Ibiza Annual 2013 (2013) (2013)").exists()


def test_strip_year_keeps_title_years_and_other_years():
    from slskd_mcp.organize import strip_year
    assert strip_year("1989 (2014)", "2014") == "1989"
    assert strip_year("1989", "1989") == "1989"              # the year IS the title
    assert strip_year("Live [1977]", "1977") == "Live"
    assert strip_year("Hits (Remastered 2011)", "2011") == "Hits (Remastered 2011)"
    assert strip_year("Album (1999)", "2005") == "Album (1999)"


@pytest.mark.parametrize("va", ["Artistes divers", "Various Artists", "VA", "Verschiedene Interpreten"])
def test_single_track_from_compilation_goes_to_artist_singles(tmp_path, va):
    src = tagged_mp3(tmp_path / "Disc 01" / "1-05. Axwell - Center Of The Universe.mp3",
                     albumartist=va, artist="Axwell", album="Ibiza Annual 2013 (2013)", date="2013")
    out = organize(tmp_path, [str(src)], FB, kind="track")
    assert (tmp_path / "Axwell" / "Singles" / src.name).exists(), out
    assert "Disc 01" in out["removed_empty_folders"]


def test_compilation_flag_alone_counts(tmp_path):
    src = tagged_mp3(tmp_path / "dl" / "05 - Song.mp3", albumartist="DJ Mixer", artist="Axwell",
                     album="Mix", compilation="1")
    organize(tmp_path, [str(src)], FB, kind="track")
    assert (tmp_path / "Axwell" / "Singles" / "05 - Song.mp3").exists()


def test_album_job_from_compilation_keeps_album_folder(tmp_path):
    src = tagged_mp3(tmp_path / "dl" / "01 - A.mp3", albumartist="Various Artists", artist="Axwell",
                     album="Ibiza Annual 2013", date="2013")
    organize(tmp_path, [str(src)], FB, kind="album")
    assert (tmp_path / "Various Artists" / "Ibiza Annual 2013 (2013)" / "01 - A.mp3").exists()


def test_single_track_from_artist_album_keeps_album_folder(tmp_path):
    src = tagged_mp3(tmp_path / "dl" / "03 - B.mp3", albumartist="Axwell", artist="Axwell",
                     album="Real Album", date="2015")
    organize(tmp_path, [str(src)], FB, kind="track")
    assert (tmp_path / "Axwell" / "Real Album (2015)" / "03 - B.mp3").exists()
