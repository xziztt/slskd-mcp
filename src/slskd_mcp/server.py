"""MCP server exposing the slskd acquisition workflow.

Transports:
  slskd-mcp                 streamable HTTP on $HOST:$PORT/mcp, Bearer $MCP_TOKEN required
  slskd-mcp --stdio         stdio, for harnesses that spawn the server locally
"""
from __future__ import annotations

import argparse
import contextlib
import hmac
import logging
from typing import Annotated, Any

from pydantic import Field

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ToolAnnotations

from .config import Settings
from .service import Service

log = logging.getLogger("slskd_mcp")

INSTRUCTIONS = """\
Downloads music through the user's own Soulseek client (slskd), matching exactly what was asked for.

Workflow: call `acquire` with the artist plus an album OR a track. It looks the release up in
MusicBrainz, searches Soulseek, scores every result against the real track list and durations,
and downloads automatically ONLY when the match is exact and lossless. Otherwise it returns
status "needs_decision" with a reason and ranked options; show those to the user (summary and
issues), ask, and act on the answer with `download(candidate_id)`, another `acquire` call (e.g.
with mbid=...), or `cancel_job`. Never pick an option on the user's behalf.

Downloads run in the background: use `get_job` to report progress and the verification result.
"""

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)


def build(service: Service) -> MCPServer:
    mcp = MCPServer("slskd-mcp", instructions=INSTRUCTIONS, version="0.1.0")

    @mcp.tool(annotations=WRITE)
    async def acquire(
        artist: Annotated[str, Field(description="Artist name")],
        ctx: Context,
        album: Annotated[str | None, Field(description="Album/EP title (album mode)")] = None,
        track: Annotated[str | None, Field(description="Song title (single-track mode). "
                                           "With `album` too, picks that album's version.")] = None,
        year: Annotated[int | None, Field(description="Original release year, to disambiguate")] = None,
        edition: Annotated[str | None, Field(description="Edition wanted, e.g. 'deluxe', "
                                             "'2011 remaster', 'japan'")] = None,
        mbid: Annotated[str | None, Field(description="MusicBrainz id from a previous "
                                          "needs_decision option (release group, release or "
                                          "recording)")] = None,
        allow_lossy: Annotated[bool, Field(description="User pre-approved lossy if no lossless "
                                           "copy exists")] = False,
        allow_duplicate: Annotated[bool, Field(description="User confirmed downloading even if "
                                               "it is already in the library")] = False,
        include_variants: Annotated[bool, Field(description="Allow live/remix/instrumental etc. "
                                                "versions")] = False,
        skip_musicbrainz: Annotated[bool, Field(description="Match by names only, for releases "
                                                "missing from MusicBrainz. Never auto-downloads.")] = False,
        also_known_as: Annotated[list[str] | None, Field(description="Other spellings of the "
                                 "album/track title, e.g. the original-script title ('プリズム') "
                                 "alongside the romanised one ('Prism')")] = None,
    ) -> dict[str, Any]:
        """Find and download exactly the requested album or track.

        Auto-downloads only an exact, lossless match. Otherwise returns status
        "needs_decision" with options for the user to choose from.
        """
        async def progress(p: float, msg: str) -> None:
            with contextlib.suppress(Exception):
                await ctx.report_progress(p, 1.0, msg)

        return await service.acquire(
            artist=artist, album=album, track=track, year=year, edition=edition, mbid=mbid,
            allow_lossy=allow_lossy, allow_duplicate=allow_duplicate,
            include_variants=include_variants, skip_musicbrainz=skip_musicbrainz,
            also_known_as=also_known_as, progress=progress)

    @mcp.tool(annotations=READ)
    async def find_candidates(
        artist: str, ctx: Context, album: str | None = None, track: str | None = None,
        year: int | None = None, edition: str | None = None, mbid: str | None = None,
        include_variants: bool = False, skip_musicbrainz: bool = False,
        also_known_as: list[str] | None = None,
    ) -> dict[str, Any]:
        """Like acquire, but never downloads: returns ranked candidates (each with a
        candidate_id usable with `download`)."""
        async def progress(p: float, msg: str) -> None:
            with contextlib.suppress(Exception):
                await ctx.report_progress(p, 1.0, msg)

        return await service.acquire(
            artist=artist, album=album, track=track, year=year, edition=edition, mbid=mbid,
            auto=False, allow_duplicate=True, include_variants=include_variants,
            skip_musicbrainz=skip_musicbrainz, also_known_as=also_known_as, progress=progress)

    @mcp.tool(annotations=READ)
    async def resolve_release(
        artist: str, album: str | None = None, track: str | None = None,
        year: int | None = None, edition: str | None = None, mbid: str | None = None,
    ) -> dict[str, Any]:
        """Look up canonical MusicBrainz metadata (track list, durations) without searching
        Soulseek. Returns options if the request is ambiguous."""
        r = await service.resolve(artist=artist, album=album, track=track, year=year,
                                  edition=edition, mbid=mbid)
        for k in ("release", "track"):
            if r.get(k) is not None and hasattr(r[k], "to_dict"):
                r[k] = r[k].to_dict()
        return r

    @mcp.tool(annotations=WRITE)
    async def download(
        candidate_id: Annotated[str, Field(description="e.g. 'j12-c2', from a needs_decision "
                                           "or find_candidates result")],
    ) -> dict[str, Any]:
        """Download the candidate the user chose."""
        return await service.download(candidate_id)

    @mcp.tool(annotations=READ)
    async def get_job(job_id: int) -> dict[str, Any]:
        """Status of a job: progress, fallbacks tried, verification and tag warnings, or the
        options still waiting for a decision."""
        return await service.job_status(job_id)

    @mcp.tool(annotations=READ)
    async def list_jobs(active_only: bool = True, limit: int = 20) -> dict[str, Any]:
        """Recent jobs. active_only=true lists those downloading or awaiting a decision."""
        return {"jobs": service.list_jobs(active_only, limit)}

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    async def cancel_job(job_id: int) -> dict[str, Any]:
        """Cancel a job and its unfinished transfers. Never deletes downloaded files."""
        return await service.cancel(job_id)

    @mcp.tool(annotations=READ)
    async def get_preferences() -> dict[str, Any]:
        """Current matching preferences."""
        from dataclasses import asdict
        return asdict(service.prefs())

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))
    async def set_preferences(
        min_title_score: Annotated[int | None, Field(ge=50, le=100)] = None,
        duration_tolerance_s: Annotated[float | None, Field(ge=0, le=30)] = None,
        excluded_keywords: Annotated[list[str] | None, Field(description="Extra words that "
                                     "disqualify a result unless requested")] = None,
        max_options: Annotated[int | None, Field(ge=1, le=20)] = None,
        prefer_digital: Annotated[bool | None, Field(description="Rank vinyl rips below "
                                  "digital sources")] = None,
        organize: Annotated[bool | None, Field(description="Move finished downloads into "
                            "folder_template (needs the music dir mounted read-write)")] = None,
        folder_template: Annotated[str | None, Field(description="e.g. '{artist}/{album} ({year})'; "
                                   "values come from the files' tags")] = None,
    ) -> dict[str, Any]:
        """Change matching preferences (only the fields given)."""
        changes = {k: v for k, v in dict(min_title_score=min_title_score,
                                         duration_tolerance_s=duration_tolerance_s,
                                         excluded_keywords=excluded_keywords,
                                         max_options=max_options,
                                         prefer_digital=prefer_digital, organize=organize,
                                         folder_template=folder_template).items() if v is not None}
        return service.set_prefs(changes)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request):
        from starlette.responses import JSONResponse
        return JSONResponse({"ok": True})

    return mcp


class BearerAuth:
    """Pure ASGI middleware: every HTTP request except /healthz needs the token."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") != "/healthz":
            got = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(got, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await self.app(scope, receive, send)


def http_app(settings: Settings):
    """ASGI app for uvicorn: MCP at /mcp, background worker tied to the app lifespan."""
    from starlette.applications import Starlette

    service = Service(settings)
    mcp = build(service)
    inner = mcp.streamable_http_app(host=settings.host)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        await service.start()
        async with inner.router.lifespan_context(inner):
            try:
                yield
            finally:
                await service.stop()

    outer = Starlette(lifespan=lifespan)
    outer.mount("/", inner)
    if not settings.mcp_token:
        raise SystemExit("MCP_TOKEN must be set for the HTTP transport (use --stdio for local use)")
    return BearerAuth(outer, settings.mcp_token)


def main() -> None:
    ap = argparse.ArgumentParser(prog="slskd-mcp")
    ap.add_argument("--stdio", action="store_true", help="serve over stdio instead of HTTP")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings.from_env()

    if args.stdio:
        import anyio

        service = Service(settings)
        mcp = build(service)

        async def run():
            await service.start()
            try:
                await mcp.run_stdio_async()
            finally:
                await service.stop()

        anyio.run(run)
        return

    import uvicorn

    uvicorn.run(http_app(settings), host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
