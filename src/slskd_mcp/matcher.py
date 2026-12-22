"""Score slskd search results against canonical MusicBrainz metadata.

Album mode groups files by (user, folder) and asks: does this folder contain
exactly this release, every track, at the right durations? Track mode scores
individual files.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field

from rapidfuzz import fuzz

from .musicbrainz import Release, TrackTarget
from .quality import TIER_LOSSLESS, TIER_NAMES, ext_of, fidelity, file_quality, is_audio
from .text import artist_tokens, has_variant_marker, norm, strip_feat, track_stem, variant_markers

DISC_DIR = re.compile(r"^\s*[\[(]?\s*(cd|disc|disk|vol(ume)?)\s*\.?\s*\d+\b", re.I)


@dataclass
class Prefs:
    min_title_score: int = 90
    duration_tolerance_s: float = 3.0
    excluded_keywords: list[str] = field(default_factory=list)
    max_options: int = 5
    # Vinyl rips report high bit depth/sample rate but are needle-drops, not the
    # studio master: rank them below digital sources with the same match quality.
    prefer_digital: bool = True
    # Move finished downloads into folder_template under the music dir (needs it
    # mounted read-write). Placeholders: {artist} {album} {year}, from the files' tags.
    organize: bool = False
    folder_template: str = "{artist}/{album} ({year})"

    @classmethod
    def from_dict(cls, d: dict | None) -> "Prefs":
        p = cls()
        for k, v in (d or {}).items():
            if hasattr(p, k):
                setattr(p, k, v)
        return p


@dataclass
class Candidate:
    kind: str                     # "album" | "track"
    username: str
    directory: str                # remote folder (album) or the file's folder (track)
    files: list[dict]             # [{"filename", "size", "matched_title", "length"}]
    tier: int
    quality: str
    strong: bool
    issues: list[str]
    matched: int
    expected: int
    free_slot: bool
    queue_length: int
    upload_speed: int
    total_size: int = 0
    fidelity: float = 0.0          # tie-breaker within a tier (bits x kHz, or kbps)
    vinyl: bool = False
    prefer_digital: bool = True
    id: str = ""

    def sort_key(self):
        # Lossless beats lossy first; only then are vinyl rips pushed below digital.
        return (self.strong, self.tier >= TIER_LOSSLESS, not (self.vinyl and self.prefer_digital),
                self.tier, self.fidelity, self.matched / max(self.expected, 1),
                self.free_slot,
                -min(self.queue_length, 1000), self.upload_speed)

    def summary(self) -> str:
        mb = self.total_size / 1e6
        bits = [f"{self.quality}", f"{self.matched}/{self.expected} tracks",
                f"{mb:.0f} MB", "free slot" if self.free_slot else f"queue {self.queue_length}"]
        if self.issues:
            bits.append("issues: " + "; ".join(self.issues[:3]))
        return ", ".join(bits)

    def to_dict(self, with_files: bool = False) -> dict:
        d = asdict(self)
        d["tier_name"] = TIER_NAMES.get(self.tier, "unknown")
        d["summary"] = self.summary()
        if not with_files:
            d.pop("files")
        return d




def _is_vinyl(path: str) -> bool:
    return bool(re.search(r"\b(vinyl|lp ?rip|needle ?drop)\b", path, re.I))


def _split(path: str) -> list[str]:
    return [p for p in path.replace("\\", "/").split("/") if p]


def _peer(r: dict) -> tuple[bool, int, int]:
    return bool(r.get("hasFreeUploadSlot")), int(r.get("queueLength") or 0), int(r.get("uploadSpeed") or 0)


def _title_score(title: str | list[str], basename: str, artist: str | list[str] | None,
                 album: str | list[str] | None) -> float:
    """Best similarity between any accepted title and the filename, trying each known
    artist/album name when peeling 'Artist - ' prefixes."""
    titles = [title] if isinstance(title, str) else title
    artists = [artist] if isinstance(artist, str) or artist is None else artist
    albums = [album] if isinstance(album, str) or album is None else album
    raw = norm(basename.rsplit(".", 1)[0])
    best = 0.0
    for ar in artists:
        for al in albums:
            stem = track_stem(basename, ar, al)
            bare = track_stem(basename, ar, al, drop_brackets=True)  # versions judged separately
            for t in titles:
                tn = norm(t)
                best = max(best, fuzz.ratio(tn, stem), fuzz.ratio(tn, strip_feat(stem)),
                           fuzz.ratio(tn, bare), fuzz.ratio(tn, raw))
    return best


def _artist_in_path(artist: str, path_n: str) -> bool:
    want = artist_tokens(artist)
    return (fuzz.partial_ratio(norm(artist), path_n) >= 90
            or fuzz.partial_ratio(strip_feat(artist), path_n) >= 90
            or (bool(want) and want <= set(path_n.split())))


def _excluded(text: str, request: str, prefs: Prefs) -> list[str]:
    hits = sorted(variant_markers(text) - variant_markers(request))
    w = f" {norm(text)} "
    for k in prefs.excluded_keywords:
        nk = norm(k)
        if nk and f" {nk} " in w and nk not in norm(request):
            hits.append(k)
    return hits


# ---------------------------------------------------------------- albums

def album_candidates(responses: list[dict], release: Release, prefs: Prefs,
                     request_text: str = "") -> list[Candidate]:
    tracks = release.tracks
    n = len(tracks)
    if not n:
        return []
    request_text = request_text or f"{release.artist} {release.title} {release.disambiguation}"
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    peers: dict[str, dict] = {}
    for r in responses:
        user = r.get("username", "")
        peers[user] = r
        for f in r.get("files", []):
            if f.get("isLocked") or not is_audio(f.get("filename", "")):
                continue
            parts = _split(f["filename"])
            dirs = parts[:-1]
            if dirs and DISC_DIR.match(dirs[-1]):
                dirs = dirs[:-1]  # CD1/CD2 subfolders belong to one release
            groups[(user, "\\".join(dirs))].append({**f, "_base": parts[-1]})

    out: list[Candidate] = []
    for (user, directory), files in groups.items():
        if len(files) < max(1, math.ceil(n * 0.5)):
            continue
        cand = _score_album_folder(user, directory, files, release, prefs, request_text, peers[user])
        if cand:
            out.append(cand)
    out.sort(key=Candidate.sort_key, reverse=True)
    return out


def _score_album_folder(user, directory, files, release: Release, prefs: Prefs, request_text,
                        peer) -> Candidate | None:
    tol = prefs.duration_tolerance_s
    artists = [release.artist] + list(release.artist_aliases)
    albums = [release.title] + list(release.title_aliases)
    pairs = []
    for ti, t in enumerate(release.tracks):
        for fi, f in enumerate(files):
            s = _title_score(t.title, f["_base"], artists, albums)
            if s < 60:
                continue
            fl = f.get("length")
            bonus = 0.0
            if t.length_s and fl:
                diff = abs(t.length_s - fl)
                bonus = 5 if diff <= tol else (-20 if diff > tol * 3 else -5)
            pairs.append((s + bonus, s, ti, fi))
    # Greedy one-to-one assignment, best pairs first.
    pairs.sort(reverse=True)
    used_t, used_f, assign = set(), set(), {}
    for _, s, ti, fi in pairs:
        if ti in used_t or fi in used_f:
            continue
        used_t.add(ti)
        used_f.add(fi)
        assign[ti] = (fi, s)
    if len(assign) < max(1, len(release.tracks) * 0.5):
        return None

    issues: list[str] = []
    missing, weak, dur_bad, dur_known = [], [], [], 0
    matched_files = []
    for ti, t in enumerate(release.tracks):
        if ti not in assign:
            missing.append(t.title)
            continue
        fi, s = assign[ti]
        f = files[fi]
        if s < prefs.min_title_score:
            weak.append(f"{t.title} ~ {f['_base']} ({s:.0f})")
        fl = f.get("length")
        if t.length_s and fl:
            dur_known += 1
            if abs(t.length_s - fl) > tol:
                dur_bad.append(f"{t.title} {fl}s vs {t.length_s:.0f}s")
        matched_files.append({"filename": f["filename"], "size": f.get("size", 0),
                              "matched_title": t.title, "length": fl,
                              "expected_length": t.length_s})
    extras = [files[fi]["_base"] for fi in range(len(files)) if fi not in used_f]

    if missing:
        issues.append(f"missing {len(missing)} track(s): " + ", ".join(missing[:4]))
    if weak:
        issues.append("weak title match: " + "; ".join(weak[:3]))
    if dur_bad:
        issues.append("duration mismatch: " + "; ".join(dur_bad[:3]))
    if extras:
        issues.append(f"{len(extras)} extra audio file(s) (other edition?): " + ", ".join(extras[:3]))
    needs_durations = sum(1 for t in release.tracks if t.length_s)
    if needs_durations and dur_known < needs_durations * 0.5:
        issues.append(f"durations unverifiable ({dur_known}/{len(release.tracks)} known)")
    excl = _excluded(directory + " " + " ".join(f["_base"] for f in files), request_text, prefs)
    if excl:
        issues.append("variant markers: " + ", ".join(excl))

    matched_names = {m["filename"] for m in matched_files}
    mfiles = [f for f in files if f["filename"] in matched_names]
    quals = [file_quality(f) for f in mfiles]
    tier = min(q.tier for q in quals)
    exts = {ext_of(m["filename"]) for m in matched_files}
    labels = sorted({q.label for q in quals})
    if len(exts) > 1 or len({q.tier for q in quals}) > 1:
        issues.append("mixed formats: " + ", ".join(labels))
    free, queue, speed = _peer(peer)
    return Candidate(
        kind="album", username=user, directory=directory, files=matched_files,
        tier=tier, quality=labels[0] if len(labels) == 1 else " / ".join(labels),
        strong=not issues, issues=issues, matched=len(release.tracks) - len(missing) - len(weak),
        expected=len(release.tracks), free_slot=free, queue_length=queue, upload_speed=speed,
        total_size=sum(m["size"] for m in matched_files),
        fidelity=min(fidelity(f) for f in mfiles),
        vinyl=_is_vinyl(directory), prefer_digital=prefs.prefer_digital,
    )


# ---------------------------------------------------------------- tracks

def track_candidates(responses: list[dict], target: TrackTarget, prefs: Prefs,
                     request_text: str = "") -> list[Candidate]:
    request_text = request_text or f"{target.artist} {target.title}"
    tol = prefs.duration_tolerance_s
    artists = [target.artist] + list(target.artist_aliases)
    titles = [target.title] + list(target.title_aliases)
    out: list[Candidate] = []
    for r in responses:
        user = r.get("username", "")
        free, queue, speed = _peer(r)
        for f in r.get("files", []):
            fn = f.get("filename", "")
            if f.get("isLocked") or not is_audio(fn):
                continue
            parts = _split(fn)
            base = parts[-1]
            s = _title_score(titles, base, artists, target.album)
            if s < 70:
                continue
            path_n = norm(" ".join(parts))
            artist_ok = any(_artist_in_path(a, path_n) for a in artists)
            issues = []
            if s < prefs.min_title_score:
                issues.append(f"weak title match ({s:.0f})")
            if not artist_ok:
                issues.append("artist not in path")
            fl = f.get("length")
            if target.length_s and fl:
                if abs(target.length_s - fl) > tol:
                    issues.append(f"duration {fl}s vs {target.length_s:.0f}s")
            elif target.length_s:
                issues.append("duration unknown")
            else:
                # No reference duration (not verified against MusicBrainz): never strong,
                # so it can never be auto-downloaded.
                issues.append("not verified against MusicBrainz (no reference duration)")
            excl = _excluded(base + " " + (parts[-2] if len(parts) > 1 else ""), request_text, prefs)
            if excl:
                issues.append("variant markers: " + ", ".join(excl))
            q = file_quality(f)
            if q.tier == 0:
                continue
            out.append(Candidate(
                kind="track", username=user, directory="\\".join(parts[:-1]),
                files=[{"filename": fn, "size": f.get("size", 0), "matched_title": target.title,
                        "length": fl, "expected_length": target.length_s}],
                tier=q.tier, quality=q.label, strong=not issues, issues=issues,
                matched=0 if s < prefs.min_title_score else 1, expected=1,
                free_slot=free, queue_length=queue, upload_speed=speed,
                total_size=f.get("size", 0), fidelity=fidelity(f),
                vinyl=_is_vinyl(fn), prefer_digital=prefs.prefer_digital,
            ))
    out.sort(key=Candidate.sort_key, reverse=True)
    return out


def loose_album_candidates(responses: list[dict], artist: str, album: str,
                           prefs: Prefs) -> list[Candidate]:
    """Name-only folder match, for releases MusicBrainz does not know. Never strong."""
    a, al = norm(artist), norm(album)
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    peers = {}
    for r in responses:
        user = r.get("username", "")
        peers[user] = r
        for f in r.get("files", []):
            if f.get("isLocked") or not is_audio(f.get("filename", "")):
                continue
            parts = _split(f["filename"])
            dirs = parts[:-1]
            if dirs and DISC_DIR.match(dirs[-1]):
                dirs = dirs[:-1]
            groups[(user, "\\".join(dirs))].append(f)
    out = []
    for (user, directory), files in groups.items():
        path = norm(directory)
        if fuzz.partial_ratio(al, path) < 90 or fuzz.partial_ratio(a, path) < 90:
            continue
        quals = [file_quality(f) for f in files]
        labels = sorted({q.label for q in quals})
        excl = _excluded(directory, f"{artist} {album}", prefs)
        free, queue, speed = _peer(peers[user])
        out.append(Candidate(
            kind="album", username=user, directory=directory,
            files=[{"filename": f["filename"], "size": f.get("size", 0), "matched_title": None,
                    "length": f.get("length"), "expected_length": None} for f in files],
            tier=min(q.tier for q in quals), quality=" / ".join(labels), strong=False,
            issues=["not verified against MusicBrainz (track list unknown)"]
            + (["variant markers: " + ", ".join(excl)] if excl else []),
            matched=len(files), expected=len(files), free_slot=free, queue_length=queue,
            upload_speed=speed, total_size=sum(f.get("size", 0) for f in files),
            fidelity=min(fidelity(f) for f in files), vinyl=_is_vinyl(directory),
            prefer_digital=prefs.prefer_digital,
        ))
    out.sort(key=Candidate.sort_key, reverse=True)
    return out


def is_auto_ok(c: Candidate) -> bool:
    """The bar for downloading without asking: strong match AND lossless."""
    return c.strong and c.tier >= TIER_LOSSLESS
