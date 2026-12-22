"""Orchestration: resolve -> search -> score -> decide -> download -> watch -> verify."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict
from pathlib import Path
from typing import Awaitable, Callable

from .config import Settings
from .library import Library
from .matcher import (Candidate, Prefs, album_candidates, is_auto_ok, loose_album_candidates,
                      track_candidates)
from .musicbrainz import MusicBrainz, MusicBrainzUnavailable, Release, Track, TrackTarget
from .quality import TIER_LOSSLESS
from .slskd_client import FAILED_STATES, SUCCEEDED, SearchIncomplete, SlskdClient, SlskdError
from .store import ACTIVE, OPEN, Store
from .text import norm, search_text
from .organize import organize
from .verify import verify

log = logging.getLogger(__name__)

Progress = Callable[[float, str], Awaitable[None]]

PREF_KEYS = {
    "min_title_score": int, "duration_tolerance_s": float, "excluded_keywords": list,
    "max_options": int, "prefer_digital": bool, "organize": bool, "folder_template": str,
}


async def _noop(_p: float, _m: str) -> None:
    return None


def _release_from(d: dict) -> Release:
    d = dict(d)
    d["tracks"] = [Track(**t) for t in d.get("tracks", [])]
    return Release(**d)


class Service:
    def __init__(self, settings: Settings, *, slskd: SlskdClient | None = None,
                 mb: MusicBrainz | None = None):
        self.s = settings
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(settings.data_dir / "slskd-mcp.sqlite")
        self.library = Library(settings.music_dir, settings.data_dir / "library.sqlite",
                               settings.library_refresh_s)
        self.slskd = slskd or SlskdClient(settings.slskd_url, settings.slskd_api_key,
                                          search_gap_s=settings.search_gap_s)
        self.mb = mb or MusicBrainz(settings.mb_user_agent, base_url=settings.mb_url)
        self.audit_path = settings.data_dir / "audit.log"
        self._worker: asyncio.Task | None = None
        self._job_locks: dict[int, asyncio.Lock] = {}

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self._worker = asyncio.create_task(self._worker_loop(), name="slskd-mcp-worker")
        if self.library.available:
            asyncio.create_task(self.library.refresh(force=True))

    async def stop(self) -> None:
        if self._worker:
            self._worker.cancel()
        await self.slskd.aclose()
        await self.mb.aclose()

    # ------------------------------------------------------------ prefs
    def prefs(self) -> Prefs:
        return Prefs.from_dict(self.store.get_kv("prefs", {}))

    def set_prefs(self, changes: dict) -> dict:
        current = asdict(self.prefs())
        for k, v in changes.items():
            if k not in PREF_KEYS:
                raise ValueError(f"unknown preference {k!r}; valid: {sorted(PREF_KEYS)}")
            typ = PREF_KEYS[k]
            if typ is list and isinstance(v, str):
                v = [x.strip() for x in v.split(",") if x.strip()]
            current[k] = typ(v)
            if k == "folder_template":
                try:
                    v.format(artist="a", album="b", year="2000")
                except (KeyError, IndexError, ValueError) as e:
                    raise ValueError(f"bad folder_template {v!r}: only {{artist}} {{album}} "
                                     f"{{year}} are available ({e})") from None
                if v.startswith("/") or ".." in v.split("/"):
                    raise ValueError("folder_template must stay inside the music dir")
        self.store.set_kv("prefs", current)
        return current

    def _audit(self, action: str, **data) -> None:
        with open(self.audit_path, "a") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                "action": action, **data}) + "\n")

    # ------------------------------------------------------------ resolve
    async def resolve(self, *, artist: str, album: str | None = None, track: str | None = None,
                      year: int | None = None, edition: str | None = None, mbid: str | None = None,
                      include_variants: bool = False, also_known_as: list[str] | None = None) -> dict:
        try:
            if track:
                if mbid:
                    return {"status": "resolved", "kind": "track",
                            "track": await self.mb.track_by_recording(mbid)}
                r = await self.mb.resolve_track(artist, track, album=album,
                                                allow_variants=include_variants,
                                                aliases=also_known_as)
                return {**r, "kind": "track"}
            if not album and not mbid:
                return {"status": "error", "error": "give an album or a track"}
            if mbid:
                rel = await self.mb.release_group_or_release(mbid, edition)
                if rel is None:
                    return {"status": "not_found", "kind": "album", "mbid": mbid}
                return {"status": "resolved", "kind": "album", "release": rel}
            r = await self.mb.resolve_album(artist, album, year=year, edition=edition,
                                            aliases=also_known_as)
            return {**r, "kind": "album"}
        except MusicBrainzUnavailable as e:
            return {"status": "musicbrainz_unavailable", "error": str(e)}

    # ------------------------------------------------------------ acquire
    async def acquire(self, *, artist: str, album: str | None = None, track: str | None = None,
                      year: int | None = None, edition: str | None = None, mbid: str | None = None,
                      auto: bool = True, allow_lossy: bool = False, allow_duplicate: bool = False,
                      include_variants: bool = False, skip_musicbrainz: bool = False,
                      also_known_as: list[str] | None = None,
                      progress: Progress = _noop) -> dict:
        request = {k: v for k, v in dict(artist=artist, album=album, track=track, year=year,
                                         edition=edition, mbid=mbid).items() if v is not None}
        kind = "track" if track else "album"
        prefs = self.prefs()

        # 1. Resolve against MusicBrainz.
        await progress(0.05, "looking up MusicBrainz")
        target = None
        if not skip_musicbrainz:
            res = await self.resolve(artist=artist, album=album, track=track, year=year,
                                     edition=edition, mbid=mbid, include_variants=include_variants,
                                     also_known_as=also_known_as)
            st = res["status"]
            if st == "ambiguous":
                opts = res["options"]
                for o in opts:
                    o["mbid"] = o.pop("release_group_mbid", None) or (o.get("recording_mbids") or [None])[0]
                    o.pop("recording_mbids", None)
                return {"status": "needs_decision", "reason": "ambiguous_" + kind,
                        "message": res.get("reason"), "options": opts,
                        "next": "Ask the user which one, then call acquire again with the same "
                                "arguments plus mbid=<chosen option's mbid>."}
            if st in ("not_found", "musicbrainz_unavailable", "error"):
                return {"status": "needs_decision" if st == "not_found" else "error",
                        "reason": st, "message": res.get("error") or "not found in MusicBrainz",
                        "next": ("Check the spelling with the user. If the release really is not in "
                                 "MusicBrainz, call acquire with skip_musicbrainz=true: matching is "
                                 "then by names only and it will always ask before downloading.")
                        if st == "not_found" else "Retry in a minute."}
            target = res.get("release") or res.get("track")
        else:
            if track:
                target = TrackTarget(artist=artist, title=track, length_s=None, album=album)
        if target is not None:
            # The user's own spelling is what filenames most often use: always accept it.
            target.artist_aliases = _with(target.artist, target.artist_aliases, [artist])
            target.title_aliases = _with(target.title, target.title_aliases,
                                         [track or album or ""] + list(also_known_as or []))

        # 2. Search slskd.
        # The user's spelling first (usually what filenames say), then MusicBrainz's.
        wanted = track or album or ""
        queries = [f"{artist} {wanted}"]
        if isinstance(target, (Release, TrackTarget)):
            queries.append(f"{target.artist} {target.title}")
            for alias in target.title_aliases:
                queries.append(f"{artist} {alias}")
            if isinstance(target, Release) and len(norm(target.title)) >= 8:
                queries.append(target.title)
        queries = list(dict.fromkeys(search_text(q) for q in queries))[:3]

        responses: list[dict] = []
        cands: list[Candidate] = []
        for i, q in enumerate(queries):
            await progress(0.15 + 0.25 * i, f"searching Soulseek: {q}")
            try:
                responses = _merge(responses, await self.slskd.search(
                    q, timeout_ms=self.s.search_timeout_ms,
                    response_limit=self.s.search_response_limit,
                    file_limit=self.s.search_file_limit, max_s=self.s.search_max_s))
            except SearchIncomplete as e:
                if responses:
                    continue  # an earlier query did complete: score what we have
                return {"status": "error", "reason": "search_incomplete", "message": str(e),
                        "next": "slskd did not finish or stop the search in time, so its "
                                "results are unknown (not the same as 'nothing found'). "
                                "Retry in a minute."}
            except SlskdError as e:
                return {"status": "error", "reason": "slskd_unavailable", "message": str(e),
                        "next": "slskd is unreachable: check that its host is up and that "
                                "SLSKD_URL is correct, then retry."}
            await progress(0.3 + 0.25 * i, "scoring results")
            cands = self._score(responses, target, artist, album, track, prefs)
            if any(is_auto_ok(c) for c in cands):
                break  # a second, broader search is only for when the first finds nothing good

        # 3. Persist job + candidates.
        tdict = target.to_dict() if target is not None else None
        job_id = self.store.create_job(kind, request, tdict, "pending")
        stored = [c.to_dict(with_files=True) for c in cands[:self.s.max_candidates]]
        self.store.add_candidates(job_id, stored)
        for c, d in zip(cands, stored):
            c.id = d["id"]
        base = {"job_id": job_id, "target": _target_summary(target, request)}

        if not cands:
            self.store.update_job(job_id, status="no_results", reason="no_candidates")
            return {**base, "status": "needs_decision", "reason": "no_candidates",
                    "message": f"No matching files found on Soulseek ({len(responses)} users replied).",
                    "next": "Offer to retry later (peers come and go), or to relax matching with "
                            "set_preferences / include_variants."}

        best = cands[0]
        options = [c.to_dict() for c in cands[:prefs.max_options]]

        # 4. Already in the library? Always ask, showing both sides.
        if not allow_duplicate:
            await self.library.refresh()
            have = self._in_library(target, artist, album)
            if have:
                self.store.update_job(job_id, status="needs_decision", reason="already_in_library")
                return {**base, "status": "needs_decision", "reason": "already_in_library",
                        "existing": have[:3], "best_available": best.to_dict(), "options": options,
                        "next": "Tell the user what they already have vs. the best available, and "
                                "ask. To download anyway call download(candidate_id)."}

        # 5. Decide.
        auto_ok = is_auto_ok(best) or (allow_lossy and best.strong)
        if auto and auto_ok:
            out = await self._start_download(job_id, best.to_dict(with_files=True) | {"id": best.id})
            return {**base, **out, "chosen": best.to_dict(),
                    "alternatives": len([c for c in cands if is_auto_ok(c)]) - 1}

        if best.strong and best.tier < TIER_LOSSLESS:
            reason, msg = "no_lossless", (f"Exact match found, but the best quality available is "
                                          f"{best.quality} (no lossless copy).")
        elif not best.strong and any(c.strong for c in cands):
            reason, msg = "weak_match", "Only partial or uncertain matches."
        elif best.strong:
            reason, msg = "confirm", "Strong match found; auto-download was off."
        else:
            reason, msg = "weak_match", "No candidate fully matches the release (see issues)."
        self.store.update_job(job_id, status="needs_decision", reason=reason)
        return {**base, "status": "needs_decision", "reason": reason, "message": msg,
                "options": options,
                "next": "Show the user the options (summary + issues) and ask. Then call "
                        "download(candidate_id), or cancel_job(job_id)."}

    def _in_library(self, target, artist, album) -> list[dict]:
        if target is None:
            return self.library.find_album(artist, album or "")
        found: dict[str, dict] = {}
        for a in [target.artist] + target.artist_aliases:
            for t in [target.title] + target.title_aliases:
                hits = (self.library.find_track(a, t, target.version)
                        if isinstance(target, TrackTarget) else self.library.find_album(a, t))
                for h in hits:
                    found.setdefault(h.get("path") or h.get("directory"), h)
        return list(found.values())

    def _score(self, responses, target, artist, album, track, prefs) -> list[Candidate]:
        req = " ".join(x for x in (artist, album or "", track or "") if x)
        if isinstance(target, Release):
            return album_candidates(responses, target, prefs, req + " " + (target.disambiguation or ""))
        if isinstance(target, TrackTarget):
            return track_candidates(responses, target, prefs, f"{req} {target.version}")
        return loose_album_candidates(responses, artist, album or "", prefs)

    # ------------------------------------------------------------ download
    async def download(self, candidate_id: str) -> dict:
        cand = self.store.get_candidate(candidate_id)
        if not cand:
            return {"status": "error", "error": f"unknown candidate {candidate_id!r}"}
        job = self.store.get_job(cand["job_id"])
        if job["status"] == "downloading":
            return {"status": "error", "error": f"job {job['id']} is already downloading "
                    f"{job['chosen']}; cancel_job first to switch"}
        if job["status"] in ("completed", "completed_with_warnings"):
            return {"status": "error", "error": f"job {job['id']} already completed"}
        out = await self._start_download(job["id"], cand)
        return {"job_id": job["id"], **out, "chosen": {k: v for k, v in cand.items() if k != "files"}}

    async def _start_download(self, job_id: int, cand: dict) -> dict:
        files = [{"filename": f["filename"], "size": f["size"]} for f in cand["files"]]
        try:
            await self.slskd.enqueue(cand["username"], files)
        except SlskdError as e:
            self.store.mark_tried(cand["id"])
            self.store.update_job(job_id, status="needs_decision", reason="enqueue_failed")
            return {"status": "needs_decision", "reason": "enqueue_failed", "message": str(e)}
        self.store.mark_tried(cand["id"])
        now = time.time()
        prev = (self.store.get_job(job_id) or {}).get("state") or {}
        # The fallback bar is set by the FIRST approved candidate and kept: a lossy copy the
        # user approved may fall back to other strong copies of at least that quality.
        bar = prev.get("bar") or {"strong": bool(cand["strong"]),
                                  "tier": min(int(cand["tier"]), TIER_LOSSLESS)}
        self.store.update_job(job_id, status="downloading", reason=None, chosen=cand["id"],
                              state={"started": now, "last_progress": now, "bytes": 0, "bar": bar,
                                     "failures": prev.get("failures", [])})
        self._audit("enqueue", job=job_id, candidate=cand["id"], username=cand["username"],
                    directory=cand["directory"], files=len(files),
                    bytes=sum(f["size"] for f in files))
        return {"status": "downloading", "files": len(files),
                "size_mb": round(sum(f["size"] for f in files) / 1e6),
                "next": "Downloads run in the background. Check with get_job(job_id)."}

    async def cancel(self, job_id: int) -> dict:
        job = self.store.get_job(job_id)
        if not job:
            return {"status": "error", "error": f"unknown job {job_id}"}
        cancelled = 0
        if job["status"] == "downloading" and job["chosen"]:
            cancelled = await self._cancel_transfers(job["chosen"])
        self.store.update_job(job_id, status="cancelled", reason="by user")
        self._audit("cancel", job=job_id, candidate=job.get("chosen"), transfers=cancelled)
        return {"job_id": job_id, "status": "cancelled", "transfers_cancelled": cancelled,
                "note": "Files already downloaded are left on disk."}

    async def _cancel_transfers(self, cid: str) -> int:
        cand = self.store.get_candidate(cid)
        wanted = {f["filename"] for f in cand["files"]}
        n = 0
        for t in await self.slskd.user_downloads(cand["username"]):
            if t.get("filename") in wanted and not str(t.get("state", "")).startswith("Completed"):
                try:
                    await self.slskd.cancel(cand["username"], t["id"])
                    n += 1
                except SlskdError as e:
                    log.warning("cancel failed: %s", e)
        return n

    # ------------------------------------------------------------ status
    async def job_status(self, job_id: int) -> dict:
        job = self.store.get_job(job_id)
        if not job:
            return {"status": "error", "error": f"unknown job {job_id}"}
        out = {k: job[k] for k in ("id", "kind", "request", "status", "reason", "chosen", "result")}
        out["target"] = _target_summary_dict(job.get("target"), job["request"])
        if job["status"] == "downloading" and job["chosen"]:
            try:
                out["progress"] = await self._progress(job["chosen"])
            except SlskdError as e:
                out["progress"] = {"error": str(e)}
        if job["status"] == "needs_decision":
            cands = [c for c in self.store.job_candidates(job_id) if not c["tried"]]
            out["options"] = [{k: v for k, v in c.items() if k != "files"}
                              for c in cands[:self.prefs().max_options]]
        out["tried"] = [c["id"] for c in self.store.job_candidates(job_id) if c["tried"]]
        return out

    async def _progress(self, cid: str) -> dict:
        cand = self.store.get_candidate(cid)
        wanted = {f["filename"]: f for f in cand["files"]}
        transfers = {t["filename"]: t for t in await self.slskd.user_downloads(cand["username"])
                     if t.get("filename") in wanted}
        states: dict[str, int] = {}
        done = total = 0
        for fn, f in wanted.items():
            t = transfers.get(fn)
            st = t.get("state", "Missing") if t else "Missing"
            states[st] = states.get(st, 0) + 1
            total += f["size"]
            done += (t or {}).get("bytesTransferred", 0) or 0
        return {"username": cand["username"], "states": states,
                "percent": round(100 * done / total, 1) if total else 0.0,
                "mb_done": round(done / 1e6), "mb_total": round(total / 1e6)}

    def list_jobs(self, active_only: bool = True, limit: int = 20) -> list[dict]:
        jobs = self.store.list_jobs(OPEN if active_only else None, limit)
        return [{"id": j["id"], "kind": j["kind"], "status": j["status"], "reason": j["reason"],
                 "target": _target_summary_dict(j.get("target"), j["request"]),
                 "chosen": j["chosen"]} for j in jobs]

    # ------------------------------------------------------------ worker
    async def _worker_loop(self) -> None:
        while True:
            try:
                for job in self.store.list_jobs(ACTIVE, limit=100):
                    lock = self._job_locks.setdefault(job["id"], asyncio.Lock())
                    async with lock:
                        await self._tick(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("worker tick failed")
            await asyncio.sleep(self.s.worker_interval_s)

    async def _tick(self, job: dict) -> None:
        job = self.store.get_job(job["id"])  # re-read under the lock
        if job["status"] != "downloading":
            return
        cid = job["chosen"]
        cand = self.store.get_candidate(cid)
        state = job.get("state") or {}
        now = time.time()
        try:
            transfers = {t["filename"]: t for t in await self.slskd.user_downloads(cand["username"])}
        except SlskdError as e:
            # slskd down (machine off / in Windows): don't count this time against the peer.
            state["slskd_down"] = str(e)
            state["last_progress"] = now
            self.store.update_job(job["id"], state=state)
            return
        state.pop("slskd_down", None)

        wanted = [f["filename"] for f in cand["files"]]
        rows = [transfers.get(fn) for fn in wanted]
        succeeded = sum(1 for t in rows if t and t.get("state") == SUCCEEDED)
        failed = [t for t in rows if t and t.get("state") in FAILED_STATES]
        missing = sum(1 for t in rows if t is None)
        bytes_now = sum((t or {}).get("bytesTransferred", 0) or 0 for t in rows)

        if bytes_now > state.get("bytes", 0):
            state["bytes"] = bytes_now
            state["last_progress"] = now
        state["missing_polls"] = state.get("missing_polls", 0) + 1 if missing else 0

        if succeeded == len(wanted):
            await self._finish(job, cand)
            return

        reason = None
        if failed:
            reason = f"{len(failed)} transfer(s) failed: {failed[0].get('state')}"
        elif state["missing_polls"] >= 3:
            reason = f"{missing} transfer(s) disappeared from slskd (removed in the UI?)"
        elif bytes_now == 0 and now - state.get("started", now) > self.s.queue_timeout_s:
            reason = f"still queued at the peer after {self.s.queue_timeout_s / 60:g} min"
        elif bytes_now > 0 and now - state.get("last_progress", now) > self.s.stall_timeout_s:
            reason = f"stalled for {self.s.stall_timeout_s / 60:g} min"

        if reason is None:
            self.store.update_job(job["id"], state=state)
            return
        await self._fallback(job, cand, reason, state, partial=succeeded)

    async def _fallback(self, job: dict, cand: dict, reason: str, state: dict, partial: int) -> None:
        await self._cancel_transfers(cand["id"])
        history = state.setdefault("failures", [])
        history.append({"candidate": cand["id"], "reason": reason, "files_completed": partial})
        self._audit("fallback", job=job["id"], candidate=cand["id"], reason=reason)
        bar = state.get("bar") or {"strong": True, "tier": TIER_LOSSLESS}
        self.store.update_job(job["id"], state=state)
        for nxt in self.store.job_candidates(job["id"]):
            # Only switch automatically to a strong match at least as good as what was
            # approved. A hand-picked weak match never falls back silently.
            if nxt["tried"] or not bar["strong"] or not nxt["strong"] or nxt["tier"] < bar["tier"]:
                continue
            out = await self._start_download(job["id"], nxt)
            if out["status"] == "downloading":
                return
            history.append({"candidate": nxt["id"], "reason": out.get("message", "enqueue failed"),
                            "files_completed": 0})
        self.store.update_job(job["id"], status="needs_decision", reason="fallback_exhausted",
                              state=state)

    async def _finish(self, job: dict, cand: dict) -> None:
        prefs = self.prefs()
        result = await asyncio.to_thread(verify, self.s.music_dir, cand["files"],
                                         prefs.duration_tolerance_s, job["kind"])
        if prefs.organize and result.get("verified"):
            t = job.get("target") or {}
            fallback = {"artist": t.get("artist", ""), "year": t.get("year"),
                        "album": t.get("album") if "tracks" not in t else t.get("title")}
            org = await asyncio.to_thread(organize, self.s.music_dir, result.get("files", []),
                                          fallback, prefs.folder_template, job["kind"])
            result["organize"] = org
            if org.get("location"):
                result["location"] = [org["location"]]
            self._audit("organize", job=job["id"], **{k: org.get(k) for k in ("location", "moved", "errors")})
        status = "completed"
        if result.get("verified") is False or result.get("tag_warnings") or \
                (result.get("organize") and result["organize"].get("errors")):
            status = "completed_with_warnings"
        self.store.update_job(job["id"], status=status, result=result)
        self._audit("completed", job=job["id"], candidate=cand["id"], status=status)
        if self.library.available:
            asyncio.create_task(self.library.refresh(force=True))


def _with(canonical: str, existing: list[str], extra: list[str]) -> list[str]:
    seen, out = {norm(canonical)}, []
    for n in list(existing) + list(extra):
        if n and norm(n) and norm(n) not in seen:
            seen.add(norm(n))
            out.append(n)
    return out


def _merge(a: list[dict], b: list[dict]) -> list[dict]:
    by_user = {r["username"]: {**r, "files": list(r.get("files", []))} for r in a}
    for r in b:
        u = r["username"]
        if u not in by_user:
            by_user[u] = {**r, "files": list(r.get("files", []))}
            continue
        seen = {f["filename"] for f in by_user[u]["files"]}
        by_user[u]["files"].extend(f for f in r.get("files", []) if f["filename"] not in seen)
    return list(by_user.values())


def _target_summary(target, request: dict) -> str:
    if isinstance(target, Release):
        y = f" ({target.year})" if target.year else ""
        ed = f" [{target.disambiguation}]" if target.disambiguation else ""
        return f"{target.artist} - {target.title}{y}{ed}, {len(target.tracks)} tracks"
    if isinstance(target, TrackTarget):
        ln = f" ({int(target.length_s // 60)}:{int(target.length_s % 60):02d})" if target.length_s else ""
        v = f" [{target.version}]" if target.version else ""
        return f"{target.artist} - {target.title}{v}{ln}"
    return " - ".join(str(v) for v in request.values()) + " (unverified)"


def _target_summary_dict(t: dict | None, request: dict) -> str:
    if not t:
        return _target_summary(None, request)
    if "tracks" in t:
        return _target_summary(_release_from(t), request)
    return _target_summary(TrackTarget(**t), request)
