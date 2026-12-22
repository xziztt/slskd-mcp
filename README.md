# slskd-mcp

An MCP server that downloads exactly the album or track you ask for through your own
[slskd](https://github.com/slskd/slskd) Soulseek client.

You say "Boards of Canada, Geogaddi". The server looks the release up in MusicBrainz to get the
real track list and durations, searches Soulseek, and scores every folder against that metadata.
It downloads on its own only when a match is **exact and lossless**. In every other case it asks
first.

## How it decides

| Situation | Result |
|---|---|
| Complete folder, every title matches, durations within ±3 s, lossless | **auto-download** of the highest quality (24-bit > 16-bit; vinyl rips rank below digital) |
| Exact match exists, but only lossy | `needs_decision` / `no_lossless` |
| Missing tracks, extra tracks (other edition), wrong durations, live/remix markers | `needs_decision` / `weak_match`, listing the issues |
| Several releases or song versions (album version vs radio edit) | `needs_decision` / `ambiguous_*`, options with `mbid` |
| Already in the library | `needs_decision` / `already_in_library`, what you have vs. the best available |
| Peer rejects, errors, stays queued for 30 min, or stalls for 10 min | automatic fallback to the next candidate that meets the same bar, otherwise asks |

Every "ask" is a plain tool result (`status: needs_decision`, `options`, `next`). The server
doesn't use MCP elicitation, so this works in any harness.

After a download completes, the server checks the files on disk: presence, durations, and tag
consistency (split album artist, missing track numbers). It reports problems and never modifies
file contents or tags.

**Optional: organise.** slskd saves each download under the uploader's folder name (e.g.
`[FLAC 24]/`). With `set_preferences(organize=true)`, a verified download is moved into
`folder_template` (default `{artist}/{album} ({year})`), using the values from the files' own tags
and falling back to MusicBrainz. A year already in the album tag (`Album (2013)`) is not added
twice. A single track taken from a compilation (`compilation=1`, or an album artist such as
"Various Artists" / "Artistes divers") is filed as `{artist}/Singles/` under the track's own artist.
Files are renamed on the same filesystem; tags are never changed.
Only the job's own files move, nothing is overwritten (a clash goes to `Album (Year) (2)`), and the
old folder is removed only if it ends up empty. This needs `MUSIC_DIR` to be writable; on a
read-only mount the step is skipped and reported.

## Tools

`acquire`, `find_candidates`, `resolve_release`, `download`, `get_job`, `list_jobs`,
`cancel_job`, `get_preferences`, `set_preferences`.

## Configuration (environment)

| Var | Default | |
|---|---|---|
| `SLSKD_URL` | required | slskd web API, e.g. `http://127.0.0.1:5030` |
| `SLSKD_API_KEY` | required | slskd API key with role `readwrite` (`web.authentication.api_keys` in `slskd.yml`) |
| `MCP_TOKEN` | required for HTTP | Bearer token every client must send |
| `MUSIC_DIR` | unset | slskd's **download directory** as seen by this process (read-only is enough). Without it, the duplicate check and post-download verification are skipped |
| `DATA_DIR` | `./data` | SQLite job store, library index, `audit.log` |
| `HOST`, `PORT` | `127.0.0.1`, `8090` | listen address |
| `SEARCH_TIMEOUT_MS` | `15000` | slskd's search inactivity timeout (restarts with every reply) |
| `SEARCH_MAX_S` | `60` | hard cap per search; it is then stopped, keeping the replies so far |
| `SEARCH_GAP_S` | `5` | minimum pause between searches (the Soulseek server penalises floods) |
| `SEARCH_RESPONSE_LIMIT`, `SEARCH_FILE_LIMIT` | `200`, `10000` | per-search caps |
| `QUEUE_TIMEOUT_MIN` | `30` | still queued at the peer after this long, so fall back to the next candidate |
| `STALL_TIMEOUT_MIN` | `10` | started but no progress for this long, so fall back |
| `MAX_CANDIDATES` | `25` | candidates kept per job (the fallback pool) |
| `WORKER_INTERVAL_S` | `10` | how often running downloads are checked |
| `LIBRARY_REFRESH_S` | `600` | minimum interval between library re-scans |
| `MB_USER_AGENT` | `slskd-mcp/0.1.0` | MusicBrainz asks clients to identify themselves; adding a contact is polite |
| `MB_URL` | `https://musicbrainz.org/ws/2` | point at a MusicBrainz mirror if you run one |

Matching rules (title threshold, duration tolerance, excluded words, vinyl preference) can be
changed at runtime with `set_preferences`. They are stored in `DATA_DIR`.

**Assumption:** verification expects slskd's default download layout,
`<download dir>/<uploader's folder name>/<file>`. If slskd is configured differently, downloads
still work, but verification will report files as not found.

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
cp .env.example .env            # fill in SLSKD_URL, SLSKD_API_KEY, MCP_TOKEN
set -a; . ./.env; set +a
.venv/bin/slskd-mcp             # HTTP on 127.0.0.1:8090/mcp
.venv/bin/slskd-mcp --stdio     # or stdio, for harnesses that spawn the server
.venv/bin/pytest
.venv/bin/python scripts/mcp_call.py list
```

## Deploy (container)

```bash
cp deploy/deploy.env.example deploy/deploy.env   # your paths, ports, hostname (git-ignored)
python3 deploy/render.py                          # -> deploy/build/ (git-ignored)
```

This renders four files from `deploy/templates/`:

- `slskd-mcp.env`: secrets. Paste the slskd API key in; an `MCP_TOKEN` is generated for you. Put it at `ENV_FILE`, mode 600
- `slskd-mcp.container`: rootless Podman quadlet, for `~/.config/containers/systemd/`
- `compose.yaml`: the Docker Compose equivalent
- `Caddyfile`: a reverse-proxy block (TLS, no buffering for streamed progress)

Then build and start it:

```bash
podman build -t localhost/slskd-mcp:0.1.0 .      # or: docker compose -f deploy/build/compose.yaml build
mkdir -p "$DATA_DIR_HOST"
systemctl --user daemon-reload && systemctl --user start slskd-mcp
#   or: docker compose -f deploy/build/compose.yaml up -d
```

Keep the published port on loopback and expose it only through the reverse proxy, ideally on a
private network or VPN. The server can start downloads on your Soulseek account.

## Connect a client

Any MCP client that supports streamable HTTP with a custom header works.

OpenCode (`opencode.json`):

```json
{
  "mcp": {
    "slskd": {
      "type": "remote",
      "url": "https://slskd-mcp.example.com/mcp",
      "headers": { "Authorization": "Bearer {env:SLSKD_MCP_TOKEN}" }
    }
  }
}
```

Claude Code:

```bash
claude mcp add --transport http slskd https://slskd-mcp.example.com/mcp \
  --header "Authorization: Bearer $SLSKD_MCP_TOKEN"
```

Local stdio (any harness): command `slskd-mcp --stdio` with the environment variables above.

## Known limits

- A FLAC transcoded from MP3 can't be detected from metadata. That needs spectral analysis (not done).
- slskd saves multi-disc folders as separate `CD1/`, `CD2/` directories (slskd behaviour).
- MusicBrainz sometimes rate-limits all anonymous clients. The server retries with backoff and
  then reports `musicbrainz_unavailable`.

## License

MIT. See [LICENSE](LICENSE).
