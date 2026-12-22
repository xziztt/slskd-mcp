"""Read-only index of the local music library, for the "already have it?" check.

Tags are read with mutagen and cached in SQLite keyed on (path, mtime, size), so
only new or changed files are re-read on refresh. Never writes to the library.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

from rapidfuzz import fuzz

from .quality import AUDIO_EXT, TIER_NAMES, file_quality
from .text import has_variant_marker, norm, strip_feat

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS library (
    path TEXT PRIMARY KEY, mtime REAL, size INTEGER,
    artist TEXT, albumartist TEXT, album TEXT, title TEXT,
    length REAL, ext TEXT, bits INTEGER, rate INTEGER, bitrate INTEGER
);
"""


def _first(tags, key) -> str:
    try:
        v = tags.get(key)
    except Exception:
        return ""
    if isinstance(v, list):
        return str(v[0]) if v else ""
    return str(v or "")


def _read(path: Path) -> dict:
    import mutagen

    row = {"artist": "", "albumartist": "", "album": "", "title": "", "length": None,
           "bits": None, "rate": None, "bitrate": None}
    try:
        f = mutagen.File(path, easy=True)
    except Exception as e:  # unreadable/corrupt: index by path only
        log.debug("mutagen failed on %s: %s", path, e)
        return row
    if f is None:
        return row
    if f.tags:
        for k in ("artist", "albumartist", "album", "title"):
            row[k] = _first(f.tags, k)
    info = getattr(f, "info", None)
    if info:
        row["length"] = getattr(info, "length", None)
        row["bits"] = getattr(info, "bits_per_sample", None)
        row["rate"] = getattr(info, "sample_rate", None)
        br = getattr(info, "bitrate", None)
        row["bitrate"] = int(br / 1000) if br else None
        row["codec"] = str(getattr(info, "codec", "") or "").lower()
    return row


class Library:
    def __init__(self, root: Path | None, db_path: Path, refresh_every_s: float = 600):
        self.root = root
        self.refresh_every_s = refresh_every_s
        self.db_path = db_path
        self._last_refresh = 0.0
        self._lock = asyncio.Lock()
        with self._db() as db:
            db.executescript(SCHEMA)

    @property
    def available(self) -> bool:
        return self.root is not None and self.root.is_dir()

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        return db

    async def refresh(self, force: bool = False) -> dict:
        if not self.available:
            return {"indexed": 0, "skipped": "music dir not available"}
        async with self._lock:
            if not force and time.monotonic() - self._last_refresh < self.refresh_every_s:
                return {"skipped": "fresh"}
            stats = await asyncio.to_thread(self._refresh_sync)
            self._last_refresh = time.monotonic()
            return stats

    def _refresh_sync(self) -> dict:
        t0 = time.monotonic()
        seen, read = set(), 0
        with self._db() as db:
            known = {r["path"]: (r["mtime"], r["size"]) for r in db.execute("SELECT path, mtime, size FROM library")}
            for dirpath, _dirs, files in os.walk(self.root):
                for name in files:
                    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                    if ext not in AUDIO_EXT:
                        continue
                    p = Path(dirpath, name)
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    key = str(p)
                    seen.add(key)
                    if known.get(key) == (st.st_mtime, st.st_size):
                        continue
                    row = _read(p)
                    read += 1
                    if ext == "m4a" and row.pop("codec", "") == "alac":
                        ext = "alac"
                    row.pop("codec", None)
                    db.execute(
                        "INSERT OR REPLACE INTO library VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (key, st.st_mtime, st.st_size, row["artist"], row["albumartist"],
                         row["album"], row["title"], row["length"], ext, row["bits"], row["rate"],
                         row["bitrate"]),
                    )
            gone = set(known) - seen
            db.executemany("DELETE FROM library WHERE path = ?", [(g,) for g in gone])
        return {"files": len(seen), "read": read, "removed": len(gone),
                "seconds": round(time.monotonic() - t0, 1)}

    def _rows(self) -> list[sqlite3.Row]:
        with self._db() as db:
            return db.execute("SELECT * FROM library").fetchall()

    @staticmethod
    def _quality(rows) -> tuple[int, str]:
        quals = [file_quality({"filename": r["path"], "bitDepth": r["bits"], "sampleRate": r["rate"],
                               "bitRate": None if r["ext"] in ("flac", "wav", "aiff", "alac") else r["bitrate"]})
                 for r in rows]
        tier = min(q.tier for q in quals)
        labels = sorted({q.label for q in quals})
        return tier, " / ".join(labels)

    def _artist_ok(self, r, artist: str) -> bool:
        a = norm(artist)
        for field in ("albumartist", "artist"):
            v = norm(r[field])
            if v and (fuzz.ratio(v, a) >= 90 or fuzz.ratio(strip_feat(r[field]), strip_feat(artist)) >= 90):
                return True
        # Untagged file: fall back to the path.
        return fuzz.partial_ratio(a, norm(r["path"])) >= 95 if not r["artist"] else False

    def find_album(self, artist: str, album: str) -> list[dict]:
        if not self.available:
            return []
        al = norm(album)
        by_dir: dict[str, list] = defaultdict(list)
        for r in self._rows():
            tag_album = norm(r["album"])
            album_ok = (fuzz.ratio(tag_album, al) >= 90 if tag_album
                        else fuzz.partial_ratio(al, norm(os.path.dirname(r["path"]))) >= 95)
            if album_ok and self._artist_ok(r, artist):
                by_dir[os.path.dirname(r["path"])].append(r)
        out = []
        for d, rows in by_dir.items():
            tier, label = self._quality(rows)
            out.append({"directory": d, "tracks": len(rows), "quality": label,
                        "tier": tier, "tier_name": TIER_NAMES.get(tier, "unknown")})
        return sorted(out, key=lambda x: (-x["tier"], -x["tracks"]))

    def find_track(self, artist: str, title: str, version: str = "") -> list[dict]:
        if not self.available:
            return []
        t = norm(title)
        out = []
        for r in self._rows():
            name = r["title"] or os.path.basename(r["path"]).rsplit(".", 1)[0]
            if fuzz.ratio(strip_feat(name), t) < 90 and fuzz.ratio(norm(name), t) < 90:
                continue
            if has_variant_marker(name, f"{title} {version}"):
                continue
            if not self._artist_ok(r, artist):
                continue
            tier, label = self._quality([r])
            out.append({"path": r["path"], "album": r["album"], "length": r["length"],
                        "quality": label, "tier": tier, "tier_name": TIER_NAMES.get(tier, "unknown")})
        return sorted(out, key=lambda x: -x["tier"])
