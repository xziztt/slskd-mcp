"""Settings, read once from the environment. Nothing deployment-specific is hardcoded."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


@dataclass(frozen=True)
class Settings:
    slskd_url: str
    slskd_api_key: str
    # slskd's download directory, as seen by THIS process (read-only is enough).
    # Optional: without it the duplicate check and post-download verification are skipped.
    music_dir: Path | None
    data_dir: Path
    mcp_token: str | None
    host: str = "127.0.0.1"
    port: int = 8090
    # MusicBrainz asks clients to identify themselves; add a contact URL/email if you like.
    mb_user_agent: str = "slskd-mcp/0.1.0"
    mb_url: str = "https://musicbrainz.org/ws/2"
    # Soulseek search
    search_timeout_ms: int = 15000     # slskd's inactivity timeout (restarts on each reply)
    search_max_s: float = 60.0         # hard cap; the search is then stopped, keeping its results
    search_gap_s: float = 5.0          # minimum pause between searches (server penalises floods)
    search_response_limit: int = 200
    search_file_limit: int = 10000
    # Background worker / fallback
    worker_interval_s: float = 10.0
    queue_timeout_s: float = 30 * 60   # still queued at the peer -> try the next candidate
    stall_timeout_s: float = 10 * 60   # started but no progress -> try the next candidate
    max_candidates: int = 25           # candidates stored per job (fallback pool)
    library_refresh_s: float = 600     # minimum interval between library re-scans

    @classmethod
    def from_env(cls) -> "Settings":
        url = _env("SLSKD_URL")
        key = _env("SLSKD_API_KEY")
        if not url or not key:
            raise SystemExit("SLSKD_URL and SLSKD_API_KEY must be set")
        music = _env("MUSIC_DIR")
        d = cls.__dataclass_fields__
        return cls(
            slskd_url=url.rstrip("/"),
            slskd_api_key=key,
            music_dir=Path(music) if music else None,
            data_dir=Path(_env("DATA_DIR", "./data")),
            mcp_token=_env("MCP_TOKEN"),
            host=_env("HOST", d["host"].default),
            port=int(_env("PORT", str(d["port"].default))),
            mb_user_agent=_env("MB_USER_AGENT", d["mb_user_agent"].default),
            mb_url=_env("MB_URL", d["mb_url"].default).rstrip("/"),
            search_timeout_ms=int(_env("SEARCH_TIMEOUT_MS", str(d["search_timeout_ms"].default))),
            search_max_s=float(_env("SEARCH_MAX_S", str(d["search_max_s"].default))),
            search_gap_s=float(_env("SEARCH_GAP_S", str(d["search_gap_s"].default))),
            search_response_limit=int(_env("SEARCH_RESPONSE_LIMIT", str(d["search_response_limit"].default))),
            search_file_limit=int(_env("SEARCH_FILE_LIMIT", str(d["search_file_limit"].default))),
            worker_interval_s=float(_env("WORKER_INTERVAL_S", str(d["worker_interval_s"].default))),
            queue_timeout_s=float(_env("QUEUE_TIMEOUT_MIN", str(d["queue_timeout_s"].default / 60))) * 60,
            stall_timeout_s=float(_env("STALL_TIMEOUT_MIN", str(d["stall_timeout_s"].default / 60))) * 60,
            max_candidates=int(_env("MAX_CANDIDATES", str(d["max_candidates"].default))),
            library_refresh_s=float(_env("LIBRARY_REFRESH_S", str(d["library_refresh_s"].default))),
        )
