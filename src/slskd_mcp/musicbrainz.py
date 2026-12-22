"""Resolve a loose request ("artist + album" or "artist + track") to canonical
MusicBrainz metadata: exact titles, track list and durations.

MusicBrainz allows 1 request/s per client and requires a descriptive User-Agent.
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx
from rapidfuzz import fuzz

from .text import EDIT_WORDS, has_variant_marker, norm, variant_markers

MB = "https://musicbrainz.org/ws/2"


class MusicBrainzUnavailable(RuntimeError):
    pass


@dataclass
class Track:
    disc: int
    position: int
    title: str
    length_s: float | None


@dataclass
class Release:
    mbid: str
    release_group_mbid: str
    artist: str
    title: str
    year: int | None
    disambiguation: str = ""
    tracks: list[Track] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TrackVersion:
    """One distinct recording length for a song (album version, radio edit...)."""
    length_s: float | None
    label: str
    recording_mbids: list[str]
    release_count: int
    example_release: str


@dataclass
class TrackTarget:
    artist: str
    title: str
    length_s: float | None
    recording_mbid: str | None = None
    album: str | None = None
    version: str = ""  # e.g. "radio edit"; empty for the standard version

    def to_dict(self) -> dict:
        return asdict(self)


def _lucene(s: str) -> str:
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s)


def _credit(ac: list[dict] | None) -> str:
    if not ac:
        return ""
    return "".join(c.get("name", "") + c.get("joinphrase", "") for c in ac)


def _year(date: str | None) -> int | None:
    m = re.match(r"(\d{4})", date or "")
    return int(m.group(1)) if m else None


def _secs(ms: Any) -> float | None:
    return round(ms / 1000, 1) if isinstance(ms, (int, float)) and ms > 0 else None


class MusicBrainz:
    def __init__(self, user_agent: str, *, base_url: str = MB,
                 transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(
            base_url=base_url, headers={"User-Agent": user_agent, "Accept": "application/json"},
            timeout=30, transport=transport,
        )
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._cache: dict[tuple, Any] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str, **params) -> dict:
        key = (path, tuple(sorted(params.items())))
        if key in self._cache:
            return self._cache[key]
        params["fmt"] = "json"
        delay = 1.0
        for attempt in range(7):
            async with self._lock:
                wait = 1.1 - (time.monotonic() - self._last)
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last = time.monotonic()
                try:
                    r = await self._http.get(path, params=params)
                except httpx.HTTPError as e:
                    raise MusicBrainzUnavailable(f"MusicBrainz unreachable: {e}") from e
            # 503 = rate limited, often MusicBrainz's GLOBAL zone (it throttles all
            # anonymous traffic when busy), so back off exponentially.
            if r.status_code in (502, 503, 504):
                try:
                    hint = float(r.headers.get("Retry-After", "0"))
                except ValueError:
                    hint = 0.0
                await asyncio.sleep(max(hint, delay))
                delay = min(delay * 2, 10)
                continue
            r.raise_for_status()
            data = r.json()
            self._cache[key] = data
            return data
        raise MusicBrainzUnavailable(
            f"MusicBrainz is rate limiting (HTTP {r.status_code}, zone "
            f"{r.headers.get('x-ratelimit-zone', '?')}); try again in a minute")

    # ---------------- albums ----------------

    async def resolve_album(self, artist: str, album: str, *, year: int | None = None,
                            edition: str | None = None) -> dict:
        q = f'releasegroup:"{_lucene(album)}" AND artist:"{_lucene(artist)}"'
        data = await self._get("/release-group", query=q, limit=15)
        groups = []
        for g in data.get("release-groups", []):
            a = _credit(g.get("artist-credit"))
            a_score = max(fuzz.ratio(norm(a), norm(artist)), fuzz.token_set_ratio(norm(a), norm(artist)))
            t_score = fuzz.ratio(norm(g.get("title", "")), norm(album))
            if a_score < 85 or t_score < 80:
                continue
            gy = _year(g.get("first-release-date"))
            if year and gy and gy != year:
                continue
            groups.append({
                "release_group_mbid": g["id"], "artist": a, "title": g.get("title"),
                "year": gy, "type": g.get("primary-type"),
                "secondary_types": g.get("secondary-types", []),
                "_score": t_score + a_score / 10 + (5 if g.get("primary-type") == "Album" else 0)
                - (10 * len(g.get("secondary-types", []))),
            })
        if not groups:
            return {"status": "not_found", "query": {"artist": artist, "album": album, "year": year}}
        groups.sort(key=lambda g: g["_score"], reverse=True)
        best = groups[0]
        # Ambiguous: another group scores about the same (e.g. two albums with one name,
        # or a studio album vs. a compilation that shares its title).
        close = [g for g in groups[1:] if best["_score"] - g["_score"] < 5
                 and not g["secondary_types"]]
        if close and not year:
            opts = [best] + close
            for g in opts:
                g.pop("_score", None)
            return {"status": "ambiguous", "reason": "several release groups match",
                    "options": opts}
        release = await self._pick_release(best["release_group_mbid"], edition)
        if release is None:
            return {"status": "not_found", "reason": "release group has no usable releases",
                    "release_group_mbid": best["release_group_mbid"]}
        return {"status": "resolved", "release": release}

    async def release_by_mbid(self, mbid: str) -> Release:
        r = await self._get(f"/release/{mbid}", inc="recordings artist-credits release-groups")
        return self._to_release(r, r.get("release-group", {}).get("id", ""))

    async def release_group_or_release(self, mbid: str, edition: str | None = None) -> Release | None:
        """Accept either a release MBID or a release-group MBID."""
        try:
            return await self.release_by_mbid(mbid)
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 404:
                raise
        return await self._pick_release(mbid, edition)

    async def _pick_release(self, rg_mbid: str, edition: str | None) -> Release | None:
        data = await self._get("/release", **{"release-group": rg_mbid},
                               inc="recordings artist-credits release-groups", limit=100)
        rels = [r for r in data.get("releases", []) if r.get("media")]
        if not rels:
            return None
        official = [r for r in rels if r.get("status") == "Official"] or rels

        def tcount(r):
            return sum(len(m.get("tracks") or []) for m in r["media"])

        if edition:
            def ed_score(r):
                label = norm(f"{r.get('title', '')} {r.get('disambiguation', '')} "
                             + " ".join(m.get("format") or "" for m in r["media"]))
                return fuzz.partial_ratio(norm(edition), label)
            official.sort(key=ed_score, reverse=True)
            chosen = official[0]
        else:
            # The standard edition: the most common track count among official
            # releases; within that, no disambiguation ("deluxe", "remaster"...),
            # then the earliest, then a CD/digital pressing.
            common = Counter(tcount(r) for r in official).most_common(1)[0][0]
            pool = [r for r in official if tcount(r) == common]
            fmt_rank = {"CD": 0, "Digital Media": 1}

            def key(r):
                fmts = [m.get("format") or "" for m in r["media"]]
                return (1 if r.get("disambiguation") else 0,
                        r.get("date") or "9999",
                        min((fmt_rank.get(f, 5) for f in fmts), default=5))
            pool.sort(key=key)
            chosen = pool[0]
        return self._to_release(chosen, rg_mbid)

    def _to_release(self, r: dict, rg_mbid: str) -> Release:
        tracks = []
        for m in r.get("media", []):
            for t in m.get("tracks") or []:
                tracks.append(Track(
                    disc=m.get("position") or 1,
                    position=t.get("position") or 0,
                    title=t.get("title") or t.get("recording", {}).get("title", ""),
                    length_s=_secs(t.get("length") or t.get("recording", {}).get("length")),
                ))
        return Release(
            mbid=r["id"], release_group_mbid=rg_mbid,
            artist=_credit(r.get("artist-credit")), title=r.get("title", ""),
            year=_year((r.get("release-group") or {}).get("first-release-date")) or _year(r.get("date")),
            disambiguation=r.get("disambiguation", ""),
            tracks=tracks,
        )

    # ---------------- tracks ----------------

    async def resolve_track(self, artist: str, title: str, *, album: str | None = None,
                            allow_variants: bool = False) -> dict:
        if album:
            res = await self.resolve_album(artist, album)
            if res["status"] == "resolved":
                rel: Release = res["release"]
                best = max(rel.tracks, key=lambda t: fuzz.ratio(norm(t.title), norm(title)),
                           default=None)
                if best and fuzz.ratio(norm(best.title), norm(title)) >= 85:
                    return {"status": "resolved", "track": TrackTarget(
                        artist=rel.artist, title=best.title, length_s=best.length_s,
                        album=rel.title)}
            # Fall through to a recording search if the album lookup did not pin it.

        q = f'recording:"{_lucene(title)}" AND artist:"{_lucene(artist)}"'
        # Live recordings can swamp the first page for popular songs. MusicBrainz's
        # search returns 503 for any NOT clause, so page through and filter locally.
        recordings: list[dict] = []
        for offset in (0, 100, 200):
            try:
                data = await self._get("/recording", query=q, limit=100, offset=offset)
            except MusicBrainzUnavailable:
                if not recordings:
                    raise
                break  # later pages are a nicety; work with what we have
            recordings.extend(data.get("recordings", []))
            if len(recordings) >= int(data.get("count") or 0):
                break
        recs = []
        for rec in recordings:
            a = _credit(rec.get("artist-credit"))
            if fuzz.token_set_ratio(norm(a), norm(artist)) < 85:
                continue
            if fuzz.ratio(norm(rec.get("title", "")), norm(title)) < 85:
                continue
            dis = rec.get("disambiguation", "")
            if not allow_variants and has_variant_marker(f"{rec.get('title', '')} {dis}", title,
                                                         edits_count=False):
                continue
            releases = [x for x in rec.get("releases", []) if x.get("status", "Official") == "Official"]
            if not releases:
                continue
            recs.append((rec, a, dis, releases))
        if not recs:
            return {"status": "not_found", "query": {"artist": artist, "track": title}}
        if not allow_variants:
            # The standard recording normally has no disambiguation. Keep those and the
            # edits; drop "Dolby Atmos", "drumless", "music video", "remaster"... which are
            # either oddities or duplicates of the standard cut.
            plain = [x for x in recs if not x[2] or (variant_markers(x[2]) & EDIT_WORDS)]
            recs = plain or recs

        versions = self._cluster_versions(recs)
        canonical_title = recs[0][0].get("title", title)
        canonical_artist = recs[0][1]
        # Drop rare versions (seen on a single release) when one version dominates.
        total = sum(v.release_count for v in versions)
        major = [v for v in versions if v.release_count >= max(2, total * 0.1)] or versions[:1]
        top = major[0]
        # Offer an alternative only if it is an explicit edit, or common enough to be
        # a real contender (>= 1/3 as many releases). Otherwise the top one wins.
        major = [top] + [v for v in major[1:]
                         if v.label != "standard" or v.release_count * 3 >= top.release_count]
        for v in major[1:]:
            if v.label == "standard":
                v.label = "alternate cut"
        if len(major) == 1:
            v = major[0]
            return {"status": "resolved", "track": TrackTarget(
                artist=canonical_artist, title=canonical_title, length_s=v.length_s,
                recording_mbid=v.recording_mbids[0],
                version="" if v.label == "standard" else v.label)}
        return {"status": "ambiguous", "reason": "several versions of this song exist",
                "artist": canonical_artist, "title": canonical_title,
                "options": [asdict(v) for v in major[:6]]}

    async def track_by_recording(self, mbid: str) -> TrackTarget:
        r = await self._get(f"/recording/{mbid}", inc="artist-credits")
        return TrackTarget(artist=_credit(r.get("artist-credit")), title=r.get("title", ""),
                           length_s=_secs(r.get("length")), recording_mbid=r["id"],
                           version=r.get("disambiguation", ""))

    def _cluster_versions(self, recs) -> list[TrackVersion]:
        clusters: list[dict] = []
        for rec, _a, dis, releases in recs:
            length = _secs(rec.get("length"))
            target = None
            for c in clusters:
                if length is not None and c["length"] is not None and abs(c["length"] - length) <= 4:
                    target = c
                    break
                if length is None and c["length"] is None:
                    target = c
                    break
            if target is None:
                target = {"length": length, "mbids": [], "count": 0, "labels": Counter(),
                          "example": "", "ex_rank": None}
                clusters.append(target)
            target["mbids"].append((len(releases), rec["id"]))
            target["count"] += len(releases)
            target["labels"][dis] += len(releases)
            # Example of where this version appears: the earliest album, else the earliest release.
            for x in releases:
                is_album = (x.get("release-group") or {}).get("primary-type") == "Album"
                rank = (0 if is_album else 1, x.get("date") or "9999")
                if target["example"] == "" or rank < target["ex_rank"]:
                    target["ex_rank"] = rank
                    target["example"] = f"{x.get('title', '')} ({_year(x.get('date')) or '?'})"
        out = []
        for c in sorted(clusters, key=lambda c: c["count"], reverse=True):
            label = c["labels"].most_common(1)[0][0] or "standard"
            mbids = [m for _, m in sorted(c["mbids"], reverse=True)]  # most-released first
            out.append(TrackVersion(length_s=c["length"], label=label, recording_mbids=mbids,
                                    release_count=c["count"], example_release=c["example"]))
        return out
