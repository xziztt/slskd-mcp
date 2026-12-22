"""SlskdClient.search against a scripted fake slskd (httpx.MockTransport)."""
import httpx
import pytest

from slskd_mcp.slskd_client import SearchIncomplete, SlskdClient

RESP = [{"username": "u", "files": []}]


def client(handler):
    c = SlskdClient("http://slskd", "k", search_gap_s=0, transport=httpx.MockTransport(handler))
    c.poll_s = 0.01
    c.stop_grace_s = 0.2
    return c


class Fake:
    """complete_after: number of status polls before isComplete; stop_completes: PUT ends it."""

    def __init__(self, complete_after=None, stop_completes=True):
        self.complete_after, self.stop_completes = complete_after, stop_completes
        self.polls, self.stopped, self.calls = 0, False, []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.method, req.url.path.rsplit("/searches", 1)[-1]))
        if req.method == "POST":
            return httpx.Response(200, json={})
        if req.method == "PUT":
            self.stopped = True
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(204)
        if req.url.path.endswith("/responses"):
            return httpx.Response(200, json=RESP)
        self.polls += 1
        done = (self.complete_after is not None and self.polls >= self.complete_after) or \
               (self.stopped and self.stop_completes)
        return httpx.Response(200, json={"isComplete": done})

    def methods(self):
        return [m for m, _ in self.calls]


async def test_completes_normally():
    f = Fake(complete_after=3)
    assert await client(f).search("q", max_s=5) == RESP
    assert "PUT" not in f.methods() and f.methods()[-1] == "DELETE"


async def test_slow_search_is_stopped_then_read_not_deleted_first():
    f = Fake(complete_after=None, stop_completes=True)
    assert await client(f).search("q", max_s=0.05) == RESP
    m = f.methods()
    assert m.index("PUT") < m.index("GET", m.index("PUT")) and m[-1] == "DELETE"


async def test_search_that_never_completes_raises_and_is_not_deleted():
    f = Fake(complete_after=None, stop_completes=False)
    with pytest.raises(SearchIncomplete):
        await client(f).search("q", max_s=0.05)
    m = f.methods()
    assert "DELETE" not in m
    assert not any(p.endswith("/responses") for _, p in f.calls)
