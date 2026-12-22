#!/usr/bin/env python3
"""Fill deploy/templates/* from deploy/deploy.env into deploy/build/.

    cp deploy/deploy.env.example deploy/deploy.env   # edit it
    python3 deploy/render.py
"""
import re
import secrets
import string
import sys
from pathlib import Path

HERE = Path(__file__).parent
SRC, OUT = HERE / "templates", HERE / "build"


def load(path: Path) -> dict:
    vals = {}
    for line in path.read_text().splitlines():
        line = line.split(" #", 1)[0].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip()
    return vals


def main() -> None:
    env_path = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "deploy.env"
    if not env_path.exists():
        sys.exit(f"{env_path} not found; copy deploy.env.example and edit it")
    v = load(env_path)
    v["CADDY_BIND_LINE"] = f"bind {v['CADDY_BIND']}" if v.get("CADDY_BIND") else ""
    v["MCP_TOKEN"] = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
    OUT.mkdir(exist_ok=True)
    missing = set()
    for t in sorted(SRC.iterdir()):
        text = t.read_text()
        missing |= {m for m in re.findall(r"\$\{(\w+)\}", text) if m not in v}
        out = re.sub(r"\$\{(\w+)\}", lambda m: v.get(m.group(1), m.group(0)), text)
        dest = OUT / t.name
        if t.name == "slskd-mcp.env" and dest.exists():
            print(f"kept existing {dest} (holds secrets)")
            continue
        dest.write_text(out)
        if t.name == "slskd-mcp.env":
            dest.chmod(0o600)
        print(f"wrote {dest}")
    if missing:
        sys.exit(f"unset variables: {', '.join(sorted(missing))}")


if __name__ == "__main__":
    main()
