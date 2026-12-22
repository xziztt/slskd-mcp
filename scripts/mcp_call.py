#!/usr/bin/env python3
"""Call the running server over streamable HTTP, like a real harness would.

    .venv/bin/python scripts/mcp_call.py list
    .venv/bin/python scripts/mcp_call.py acquire '{"artist": "Radiohead", "album": "In Rainbows"}'

Reads MCP_URL (default http://127.0.0.1:8090/mcp) and MCP_TOKEN from the environment.
"""
import asyncio
import json
import os
import sys

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


async def main():
    url = os.environ.get("MCP_URL", "http://127.0.0.1:8090/mcp")
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {os.environ['MCP_TOKEN']}"},
                              timeout=httpx2.Timeout(30, read=300))
    async with Client(streamable_http_client(url, http_client=http)) as c:
        if sys.argv[1] == "list":
            for t in (await c.list_tools()).tools:
                print(f"- {t.name}: {(t.description or '').splitlines()[0]}")
            return
        args = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}

        async def on_progress(progress, total, message):
            print(f"  .. {progress:.0%} {message or ''}", file=sys.stderr)

        r = await c.call_tool(sys.argv[1], args, progress_callback=on_progress)
        if r.structured_content is not None:
            print(json.dumps(r.structured_content, indent=1))
        else:
            for part in r.content:
                print(getattr(part, "text", part))
        if r.is_error:
            sys.exit(1)


asyncio.run(main())
