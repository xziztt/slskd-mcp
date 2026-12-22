"""Thin async wrapper around the slskd REST API (tested against 0.26.2)."""
from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import httpx

# Terminal transfer states reported by slskd ("Completed, <reason>").
SUCCEEDED = "Completed, Succeeded"
FAILED_STATES = (
    "Completed, Errored",
    "Completed, Rejected",
    "Completed, TimedOut",
    "Completed, Cancelled",
    "Completed, Aborted",
)


class SlskdError(RuntimeError):
    pass


class SearchIncomplete(SlskdError):
    """The search neither finished nor stopped in time; its responses are unknown."""


class SlskdClient:
    poll_s = 1.5
    stop_grace_s = 15.0

    def __init__(self, base_url: str, api_key: str, *, search_gap_s: float = 5.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        # Soulseek servers penalise clients that search too often; never run two
        # searches at once and keep a gap between them.
        self.search_gap_s = search_gap_s
        self._http = httpx.AsyncClient(
            base_url=f"{base_url}/api/v0",
            headers={"X-API-Key": api_key},
            timeout=30,
            transport=transport,
        )
        self._search_lock = asyncio.Lock()
        self._last_search = 0.0

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _req(self, method: str, path: str, **kw) -> Any:
        try:
            r = await self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise SlskdError(f"slskd unreachable: {e}") from e
        if r.status_code >= 400:
            raise SlskdError(f"slskd {method} {path} -> {r.status_code}: {r.text[:300]}")
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return r.text

    async def application(self) -> dict:
        return await self._req("GET", "/application")

    async def _wait_complete(self, sid: str, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(self.poll_s)
            s = await self._req("GET", f"/searches/{sid}")
            if s and s.get("isComplete"):
                return True
        return False

    async def search(self, text: str, *, timeout_ms: int = 15000, response_limit: int = 200,
                     file_limit: int = 10000, max_s: float = 60) -> list[dict]:
        """Run a search to completion and return the raw responses.

        slskd's searchTimeout is an INACTIVITY timeout (it restarts with every reply), so
        a popular query can run well past it. slskd only stores the responses once the
        search completes, so after max_s the search is stopped (PUT), which completes it
        and keeps what has arrived, and only then read. A search that is still running is
        never deleted: slskd would fail to finalise it ("DbUpdateConcurrencyException")."""
        async with self._search_lock:
            gap = self.search_gap_s - (time.monotonic() - self._last_search)
            if gap > 0:
                await asyncio.sleep(gap)
            sid = str(uuid.uuid4())
            await self._req("POST", "/searches", json={
                "id": sid, "searchText": text, "searchTimeout": timeout_ms,
                "responseLimit": response_limit, "fileLimit": file_limit,
            })
            complete = False
            try:
                complete = await self._wait_complete(sid, max_s)
                if not complete:
                    try:
                        await self._req("PUT", f"/searches/{sid}")   # stop; keeps responses
                    except SlskdError:
                        pass
                    complete = await self._wait_complete(sid, self.stop_grace_s)
                if not complete:
                    raise SearchIncomplete(f"search for {text!r} did not complete")
                return await self._req("GET", f"/searches/{sid}/responses") or []
            finally:
                self._last_search = time.monotonic()
                if complete:
                    try:
                        await self._req("DELETE", f"/searches/{sid}")
                    except SlskdError:
                        pass

    async def enqueue(self, username: str, files: list[dict]) -> Any:
        """files: [{"filename": <remote path>, "size": <bytes>}]"""
        return await self._req("POST", f"/transfers/downloads/{username}", json=files)

    async def user_downloads(self, username: str) -> list[dict]:
        """Flat list of this user's download transfers."""
        try:
            data = await self._req("GET", f"/transfers/downloads/{username}")
        except SlskdError as e:
            if "-> 404" in str(e):
                return []
            raise
        out: list[dict] = []
        for d in (data or {}).get("directories", []):
            out.extend(d.get("files", []))
        return out

    async def cancel(self, username: str, transfer_id: str, *, remove: bool = False) -> None:
        await self._req("DELETE", f"/transfers/downloads/{username}/{transfer_id}",
                        params={"remove": str(remove).lower()})
