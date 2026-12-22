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


class SlskdClient:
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

    async def search(self, text: str, *, timeout_ms: int = 15000, response_limit: int = 200,
                     file_limit: int = 10000) -> list[dict]:
        """Run a search to completion and return the raw responses."""
        async with self._search_lock:
            gap = self.search_gap_s - (time.monotonic() - self._last_search)
            if gap > 0:
                await asyncio.sleep(gap)
            sid = str(uuid.uuid4())
            await self._req("POST", "/searches", json={
                "id": sid, "searchText": text, "searchTimeout": timeout_ms,
                "responseLimit": response_limit, "fileLimit": file_limit,
            })
            try:
                deadline = time.monotonic() + timeout_ms / 1000 + 20
                while time.monotonic() < deadline:
                    await asyncio.sleep(1.5)
                    s = await self._req("GET", f"/searches/{sid}")
                    if s and s.get("isComplete"):
                        break
                return await self._req("GET", f"/searches/{sid}/responses") or []
            finally:
                self._last_search = time.monotonic()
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
