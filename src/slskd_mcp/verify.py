"""Post-download checks. Reads the finished files; never modifies them."""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path


def _split(path: str) -> list[str]:
    return [p for p in path.replace("\\", "/").split("/") if p]


def locate(music_dir: Path, remote_filename: str) -> Path | None:
    """slskd saves <remote parent folder>/<file> under its download directory."""
    parts = _split(remote_filename)
    base = parts[-1]
    if len(parts) >= 2:
        p = music_dir / parts[-2] / base
        if p.exists():
            return p
    p = music_dir / base
    if p.exists():
        return p
    # slskd may sanitise characters in folder names; look one level down.
    hits = []
    try:
        for d in music_dir.iterdir():
            q = d / base
            if d.is_dir() and q.exists():
                hits.append(q)
    except OSError:
        return None
    return max(hits, key=lambda q: q.stat().st_mtime) if hits else None


def _tag(tags, key) -> str:
    try:
        v = tags.get(key) if tags else None
    except Exception:
        return ""
    return str(v[0]) if isinstance(v, list) and v else str(v or "")


def verify(music_dir: Path | None, files: list[dict], tolerance_s: float, kind: str) -> dict:
    if music_dir is None or not music_dir.is_dir():
        return {"verified": None, "note": "music dir not mounted here; verification skipped"}
    import mutagen

    warnings: list[str] = []
    problems: list[str] = []
    found: list[dict] = []
    for f in files:
        p = locate(music_dir, f["filename"])
        if p is None:
            problems.append(f"not found on disk: {_split(f['filename'])[-1]}")
            continue
        try:
            m = mutagen.File(p, easy=True)
        except Exception as e:
            problems.append(f"unreadable ({e.__class__.__name__}): {p.name}")
            continue
        if m is None:
            problems.append(f"not a recognised audio file: {p.name}")
            continue
        length = getattr(m.info, "length", None)
        exp = f.get("expected_length")
        if exp and length and abs(length - exp) > tolerance_s:
            problems.append(f"{p.name}: {length:.0f}s, expected {exp:.0f}s")
        found.append({
            "path": str(p), "length": round(length, 1) if length else None,
            "artist": _tag(m.tags, "artist"), "albumartist": _tag(m.tags, "albumartist"),
            "album": _tag(m.tags, "album"), "title": _tag(m.tags, "title"),
            "tracknumber": _tag(m.tags, "tracknumber"),
        })

    # Tag sanity, reported only: Jellyfin groups albums by these tags.
    if found:
        if any(not x["title"] for x in found):
            warnings.append(f"{sum(not x['title'] for x in found)} file(s) have no title tag")
        if kind == "album":
            aa = Counter(x["albumartist"] or x["artist"] for x in found)
            if len(aa) > 1:
                warnings.append("album artist differs across tracks (Jellyfin may split the album): "
                                + ", ".join(f"{k or '<none>'} x{v}" for k, v in aa.most_common(4)))
            albums = Counter(x["album"] for x in found)
            if len(albums) > 1:
                warnings.append("album tag differs across tracks: "
                                + ", ".join(f"{k or '<none>'} x{v}" for k, v in albums.most_common(4)))
            missing_no = sum(not x["tracknumber"] for x in found)
            if missing_no:
                warnings.append(f"{missing_no} track(s) have no track number")
    folders = sorted({os.path.dirname(x["path"]) for x in found})
    return {"verified": not problems, "problems": problems, "tag_warnings": warnings,
            "location": folders, "files_checked": len(found), "files_expected": len(files),
            "files": [x["path"] for x in found]}
