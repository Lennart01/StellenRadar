# StellenRadar

Self-hosted job tracker for the German market: ghost-job detection, hybrid BM25 + LLM
matching, Discord alerts, and an application Kanban board.

## Quick start

```bash
cp .env.example .env       # fill in LLM endpoint / Discord webhook / BASIC_AUTH_*
docker compose up -d --build
```

The stack runs behind Caddy (basic auth: `BASIC_AUTH_USER` / `BASIC_AUTH_PASSWORD`).
No port is published to the host by default (deliberate: expose it yourself). To reach
the UI, either publish Caddy in your own compose override:

```yaml
services:
  caddy:
    ports:
      - "127.0.0.1:8000:8000"
```

or put a host reverse proxy in front of the Caddy container, or use
`docker compose port caddy 8000` / `docker compose exec` for quick checks.

Or run locally with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
uv run stellenradar init
# edit data/profile.yaml (or: uv run stellenradar profile init --cv cv.pdf --wo Berlin --umkreis-km 50)
uv run stellenradar run --no-llm
uv run stellenradar serve
```

## Configuration

- `data/config.yaml` — sources, schedule, LLM and notify settings (behaviour).
- `data/profile.yaml` — your search profile (titles, must-haves, seniority, languages,
  locations with radius). Nothing in the code assumes a profession or a region.
- `.env` — secrets and service endpoints: `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`,
  `DISCORD_WEBHOOK_URL`, `FLARESOLVERR_URL` (default `http://localhost:8191`; docker compose
  sets it automatically — do not set it there).

Unknown keys in `config.yaml` or `profile.yaml` are an error, so a typo or a renamed key
fails at load instead of being ignored.

Search area: every source keeps the jobs within `umkreis_km` of one of your `locations`,
plus remote jobs anywhere in Germany. Sources whose site ignores location (ATS boards,
karriere.bw, stellenanzeigen.de) are filtered client-side; stored jobs outside the area are
blocked as `outside_area`. A job whose location cannot be resolved is kept. With
`remote: remote_only`, every source also runs Germany-wide remote searches.

Place data: [GeoNames](https://www.geonames.org/) postal codes for Germany, licensed
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), bundled as
`src/stellenradar/defaults/geo_de.tsv.gz` (rebuild with `uv run python scripts/build_geo_de.py`).

Security note: the web UI has no CSRF tokens and no per-user accounts. Keep it bound to
localhost / behind your own auth proxy; do not expose it directly to the internet.

The LLM runs through any OpenAI-compatible endpoint (e.g. an on-prem Qwen on vLLM).
Check it with `uv run stellenradar test-llm`.

## CLI

| command | purpose |
| --- | --- |
| `stellenradar init` | create data dir, defaults, database |
| `stellenradar run [--source NAME] [--no-llm]` | fetch, dedup, score, notify |
| `stellenradar rescore [--llm]` | re-run matching / assessments |
| `stellenradar assess-all [--limit N]` | batch LLM-assess all unrated jobs (progress bar) |
| `stellenradar profile init --cv PATH [--force] [--wo CITY] [--umkreis-km N]` | draft profile.yaml from a CV |
| `stellenradar test-llm` | check the LLM endpoint |
| `stellenradar notify-test` | post a Discord test embed |
| `stellenradar serve [--host] [--port]` | web UI + scheduler |

See `implementation_plan.md` for the full design.