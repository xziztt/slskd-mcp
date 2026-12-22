#!/usr/bin/env python3
"""Run one slskd search and save the responses as a test fixture, scrubbed of other
users' identities: usernames become user001.., share paths keep only the last two
folders + filename (all the matcher looks at), peer tokens are dropped.

Stdlib only, so it runs before the project's venv exists.

    set -a; . ./.env; set +a
    python3 scripts/capture_fixture.py "radiohead in rainbows" tests/fixtures/radiohead_in_rainbows.json
    python3 scripts/capture_fixture.py --scrub tests/fixtures/*.json     # re-scrub existing files
"""
import json
import os
import sys
import time
import urllib.request
import uuid

KEEP_SEGMENTS = 3  # folder\folder\file


def scrub(data: dict) -> dict:
    users: dict[str, str] = {}

    def alias(u):
        return users.setdefault(u, f"user{len(users) + 1:03d}")

    def path(p):
        parts = [x for x in p.replace("/", "\\").split("\\") if x]
        # "@@abcde" is a per-user share alias: an identifier, so replace it too.
        parts = ["@@share" if x.startswith("@@") else x for x in parts[-KEEP_SEGMENTS:]]
        return "share\\" + "\\".join(parts)

    for r in data.get("responses", []):
        r["username"] = alias(r["username"])
        r.pop("token", None)
        for key in ("files", "lockedFiles"):
            for f in r.get(key, []):
                f["filename"] = path(f["filename"])
    s = data.get("search")
    if isinstance(s, dict):
        data["search"] = {k: s.get(k) for k in ("searchText", "state", "responseCount", "fileCount")}
    return data


def call(url, key, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{url}/api/v0{path}", data=data, method=method,
                                 headers={"X-API-Key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def capture(query, out):
    url, key = os.environ["SLSKD_URL"].rstrip("/"), os.environ["SLSKD_API_KEY"]
    sid = str(uuid.uuid4())
    call(url, key, "POST", "/searches", {"id": sid, "searchText": query, "searchTimeout": 15000,
                                         "responseLimit": 200, "fileLimit": 10000})
    try:
        for _ in range(60):
            time.sleep(2)
            s = call(url, key, "GET", f"/searches/{sid}")
            if s.get("isComplete"):
                break
        responses = call(url, key, "GET", f"/searches/{sid}/responses")
    finally:
        call(url, key, "DELETE", f"/searches/{sid}")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w") as f:
        json.dump(scrub({"query": query, "search": s, "responses": responses}), f, indent=1)
    files = sum(len(r.get("files", [])) for r in responses)
    print(f"{query!r}: state={s.get('state')} users={len(responses)} files={files} -> {out}")


def main():
    if sys.argv[1] == "--scrub":
        for p in sys.argv[2:]:
            with open(p) as f:
                d = json.load(f)
            if "responses" not in d:
                continue
            with open(p, "w") as f:
                json.dump(scrub(d), f, indent=1)
            print(f"scrubbed {p}")
        return
    capture(sys.argv[1], sys.argv[2])


if __name__ == "__main__":
    main()
