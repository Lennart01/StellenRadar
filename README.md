# StellenRadar

Self-hosted job tracker for the German market: ghost-job detection, hybrid BM25 + LLM
matching, Discord alerts, and an application Kanban board.

## Quick start

```bash
cp .env.example .env       # fill in LLM endpoint / Discord webhook / BASIC_AUTH_*
docker compose up -d --build
# open http://127.0.0.1:8000 (Caddy basic auth: BASIC_AUTH_USER / BASIC_AUTH_PASSWORD)
```

Or run locally with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
uv run stellenradar init
# edit data/profile.yaml (or: uv run stellenradar profile init --cv cv.pdf --wo Berlin --umkreis-km 50)
uv run stellenradar run --no-llm
uv run stellenradar serve
```

## Configuration

- `data/config.yaml` — sources, schedule, LLM and notify settings.
- `data/profile.yaml` — your search profile (titles, must-haves, seniority, languages).
- `.env` — `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`, `DISCORD_WEBHOOK_URL`, `FLARESOLVERR_URL` (needed for xing).

The LLM runs through any OpenAI-compatible endpoint (e.g. an on-prem Qwen on vLLM).
Check it with `uv run stellenradar test-llm`.

## CLI

| command | purpose |
| --- | --- |
| `stellenradar init` | create data dir, defaults, database |
| `stellenradar run [--source NAME] [--no-llm]` | fetch, dedup, score, notify |
| `stellenradar rescore [--llm]` | re-run matching / assessments |
| `stellenradar assess-all` | batch LLM-assess all unrated jobs (progress bar) |
| `stellenradar profile init --cv PATH [--force] [--wo CITY] [--umkreis-km N]` | draft profile.yaml from a CV |
| `stellenradar test-llm` | check the LLM endpoint |
| `stellenradar notify-test` | post a Discord test embed |
| `stellenradar serve [--host] [--port]` | web UI + scheduler |

See `implementation_plan.md` for the full design.