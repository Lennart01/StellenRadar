# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Job seekers in Germany, in any profession, who self-host their own job search. Each instance serves one person: their CV and `profile.yaml` define what "a good job" means, so the same tool serves a cloud engineer in Karlsruhe or an editor in Hamburg without code changes. Users are comfortable running a CLI and Docker Compose and editing YAML and `.env` files. There are no accounts or multi-user features; the web UI is the owner's private workspace.

## Product Purpose

StellenRadar is a general-purpose job search tool for the German market: it tracks openings across portals so the user can focus on jobs worth applying to. It fetches postings from multiple sources, deduplicates them cross-portal, detects "ghost jobs" (listings that are gone or perpetually reposted), scores fit with BM25 keywords plus an LLM rating, notifies via Discord when a job clears the score gate, and tracks the application pipeline (interested → applied → interview → offer → rejected → withdrawn). Success = the user finds and applies to good jobs without manually monitoring portals.

## Positioning

A profession-agnostic, self-hosted tracker that combines clean-API sources, ATS boards, and fragile scrapers into one normalized schema with liveness tracking (first/last seen, repost count, ghost score) — and does all LLM work through the user's own OpenAI-compatible endpoint (e.g. on-prem Qwen on vLLM), never a cloud service. No neighboring product combines the source taxonomy, ghost tracking, and private LLM stack.

## Operating Context

- Scheduled runs (default cron 07:00/13:00/19:00 Europe/Berlin) inside the web service; manual runs via `stellenradar run` or the Runs page.
- Profile-driven search: `data/profile.yaml` (target titles, must-haves, seniority, languages, locations with radius); drafted from a CV via `stellenradar profile init --cv`.
- Discord webhook notification for high-scoring jobs (gate: final score ≥ 75 by default).
- Deployment: Docker Compose behind Caddy with basic auth; no port published by default. Local dev via `uv run stellenradar serve`.
- Data lives in one SQLite database under `data/`; the user's running `stellenradar serve` holds it — tooling must never write it from a second connection.
- Application tracking with per-job notes, stage moves, and an LLM-drafted Anschreiben (cover letter) editable in the UI.

## Capabilities and Constraints

Sources (taxonomy: `api` | `ats` | `scraper`):
- Bundesagentur für Arbeit REST API (clean API, full open stock per query).
- JobSpy (Indeed only; LinkedIn rejected by jobspy).
- Own LinkedIn guest-API source (429 retry, capped description fetches).
- Greenhouse / Lever / Personio ATS boards (token/slug/subdomain lists).
- karriere.baden-wuerttemberg.de API (BW public sector, full stock each run).
- stellenanzeigen.de scraper (Cloudflare-protected; filtered by the profile's search area).
- Xing jobs via FlareSolverr (Cloudflare).

Search area: one location rule for every source — jobs within the radius of a profile location (bundled GeoNames gazetteer, CC BY 4.0) or remote; unknown locations are kept. `remote: remote_only` adds Germany-wide remote searches.

Matching pipeline: hard blockers (blocked reasons from profile and LLM-extracted fields, incl. `outside_area`) → BM25 keyword score that orders the LLM queue → LLM fit rating (capped per run; the prompt carries the job location). A rated job's final score is the LLM score; unrated jobs fall back to the keyword score. No local embeddings or rerankers; the LLM does all semantic work.

Constraints:
- Self-hostable and must stay behind the user's own auth proxy; no user accounts, no CSRF tokens (documented security note in README).
- LLM only via user-supplied `LLM_BASE_URL`/`LLM_API_KEY`/`LLM_MODEL` (OpenAI-compatible); Qwen-style thinking configurable via `llm.thinking_level` / `enable_thinking` (sent as `extra_body.chat_template_kwargs`).
- German-market terminology is product truth (ghost job, Anschreiben, BM25, stages above).
- Nothing profession- or person-specific in code or UI: target roles, skills, locations, and exclusions come only from the profile and CV.
- SQLite with `user_version` migrations; timestamps ISO-8601 UTC.
- `data/stellenradar.db` is held by the user's running serve process — never write it from a second connection.

## Evidence on Hand

- `implementation_plan.md` — full original design (authoritative product spec).
- `implementation_review_findings.md` — 2026-12-10 code review, ~70 findings (4 CRITICAL incl. verified C1–C4); shipped fixes: xing enrich starvation (2026-12-10), 138 tests pass.
- Existing UI: `src/stellenradar/web/` — FastAPI + Jinja + HTMX, Pico.css + `app.css` (144 lines), templates: index (Jobs list), job_detail, board (Kanban), runs, profile; partials for HTMX swaps.
- Tests: `tests/` (~21 files) covering sources, matching, dedup, ghost, pipeline, web.
- No logo, no brand assets, no testimonials, no external users or press. Do not fabricate any of these.

## Product Principles

- Truth over coverage: only notify and surface jobs that are real, alive, and fit the profile; ghost jobs and stale listings must be visible as such.
- The user owns the stack: no cloud dependencies, no telemetry, self-hostable on a single machine behind their own auth.
- Profile over code: any profession and region works by editing the profile; the tool never assumes a field.
- The LLM earns its place: semantic rating is its job; blockers and keyword ordering keep it cheap and bounded.
- Boring reliability: the pipeline must survive partial failures (scraper blocks, 429s, broken descriptions) and report them honestly in Runs.

## Accessibility & Inclusion

German-language content (job postings, Anschreiben) with an English UI shell; desktop browser use by the instance owner is the primary scene. No specific accessibility requirement established yet.