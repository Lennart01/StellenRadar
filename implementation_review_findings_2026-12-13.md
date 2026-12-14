# StellenRadar — Full Code Review (2026-12-13)

Method: 5 parallel reviewer agents (core, matching+LLM, sources, web, ops) covering every
file under `src/`, plus an independent inline pass over dedup/ghost/normalize/pipeline/cli.
Every finding below was re-verified by me at least twice — most three times, including
end-to-end reproductions (TestClient requests, real DB fixtures, real module imports).
Test suite baseline: 192 passed, ruff clean, before and during the review.

Working tree reviewed as-is. `data/stellenradar.db` untouched.

---

## HIGH

### H1 — A failed re-assessment destroys the stored LLM rating (v: reproduced e2e)
`llm/assess.py:77-85` (`_store_assessment`) + `web/app.py:467-473` (`assess_job`).
The upsert writes `result_json = excluded.result_json` unconditionally. On failure
`assess_one` passes `result=None`, so a previously stored successful `result_json` is
overwritten with NULL and `error` is set. `assess_job` then calls `rescore(...)`
unconditionally; `rescore` only trusts rows with `error IS NULL`, finds none, and sets
`llm_score=NULL`, `final_score=keyword_score`. The detail page also hides the assessment.
Reproduced end-to-end: job rated 90 → failed re-assess → `llm_score=None`, stored
`result_json=None`. Same destruction happens inside a batch (`assess_all` →
`_assess_messages` → `_store_assessment`).
Trigger: click "Re-assess with LLM" while the endpoint is briefly down.
Fix: `result_json = COALESCE(excluded.result_json, assessments.result_json)` in the upsert;
optionally skip `rescore` when `ok` is False.

### H2 — Uploading a `.md` CV deletes the live `cv.md` when the draft fails (v: reproduced e2e)
`web/app.py:820-836` (`upload_cv`). For a `.md` upload, `dest = data_dir / "cv.md"` — the
same file as the active CV. `dest.write_bytes(payload)` overwrites it **before** the draft
runs; the failure path `dest.unlink(missing_ok=True)` then deletes it. The comment at :826
("only overwrite the extracted CV once the draft actually succeeded") is violated for `.md`.
Reproduced via TestClient: after a failed `.md` upload with the LLM down, `cv.md` is gone.
Since `cv_text` feeds `profile_hash`, this also invalidates every stored assessment.
Fix: write the upload to a temp name (`cv_upload{suffix}`), extract + draft, and only
move/copy to `cv.md` on success; unlink the temp file on failure.

### H3 — docker-compose publishes no port: the web UI is unreachable (v: verified from file + git history)
`docker-compose.yml`. The `caddy` service is documented as "listens on 8000" and the README
says `open http://127.0.0.1:8000`, but **no service declares `ports:` for 8000** — only
flaresolverr publishes `127.0.0.1:8191`. Commit `f53192a` ("fix: remove listener", 3 days
ago) deleted exactly these two lines:
```
-    ports:
-      - "127.0.0.1:8000:8000"
```
A fresh `docker compose up -d --build` gives connection-refused on 8000. If the removal was
deliberate (e.g. an external proxy on the host), the README and the Caddyfile comment are
now wrong; either way the repo is inconsistent.
Fix: restore the `ports:` mapping on caddy, or update README/Caddyfile comments to describe
the intended topology.

---

## MEDIUM

### M1 — Seniority regex substring false-blocks real titles (v: verified)
`matching/blockers.py:24-26`. `_SENIORITY_PATTERNS` uses unanchored substrings:
`thesis` matches inside **synthesis**, `head of` inside **head office**, bare `leiter`
inside **tourleiter**, `erfahr` inside **Erfahrung**. Verified:
- `pre_blockers("Synthesis Engineer II", seniority=["mid","senior"])` → `['seniority:student']` — a legitimate mid/senior title hard-blocked for every non-student profile.
- `"Head Office Manager"` → `{'lead'}`; `"Tourleiterin"` → `{'lead'}`; `"mitarbeiter mit erfahrung im vertrieb"` → `{'senior'}`.
Fix: word boundaries — `\bthesis\b`, `\bhead of\b`, `\b\w*leiter\b` with the existing
`leitung`-style negation list, `\berfahr\w*\b` minus the `un` case.

### M2 — `max_limit` silently drops a `0` cap (v: verified)
`llm/assess.py:163`. `caps = [x for x in (limit, cfg.llm.batch_max_jobs) if x]` — a
configured `batch_max_jobs: 0` is filtered out by `if x`, so "assess nothing via the web
button" instead means **unlimited**. Verified: `max_limit(None, batch_max_jobs=0)` → `None`.
`assess_pending` treats `max_jobs_per_run == 0` as "no calls", so the two caps disagree on
what 0 means. Fix: `if x is not None` plus an explicit `batch_max_jobs == 0 → 0`, or reject
0 in `LLMCfg`.

### M3 — `is_germany` drops German cities outside its fixed 30-city list (v: verified)
`sources/base.py:20-25,113-129`. A location is only kept if it matches `GERMAN_CITIES`
(30 cities), a profile `locations[].wo`, contains `germany|deutschland|emea`, or equals
`"remote"`. Verified: `is_germany("TÜBINGEN")` → False, `("Halle (Saale)")` → False,
`("Ulm")`/`("Heilbronn")`/`("Konstanz")`/`("Ingolstadt")`/`("Würzburg")` → all False.
ATS postings (Greenhouse/Lever/Personio) whose location is a bare city name in any
unlisted city are silently dropped — no error, no warning; the run looks healthy. The
project's own default `cities` list (Stuttgart, Pforzheim, Tübingen, …) is mostly gap cities.
Fix: extend the list or treat any bare German city name as Germany.

### M4 — BA search stop-condition assumes the server honors `size` (v: mechanism verified, live behavior suspected)
`sources/arbeitsagentur.py:88`. `if max_ergebnisse and page * self._cfg.page_size >= max_ergebnisse: return`
computes pages from the *requested* `page_size` (default 100). If the BA gateway caps `size`
below the request (common for this API; the community spec example uses 50), page 2 trips
`2*100 >= max_ergebnisse` while only ~100 of e.g. 192 results were fetched. The crawl ends
with no error and `truncated` is never set, so `pipeline.py` marks BA healthy and the
unfetched postings get ghost-marked `gone` after 7 days.
Fix: stop on actual counts (`self.report.fetched >= max_ergebnisse` or a short page) and set
`report.truncated = True` whenever the crawl ended before `maxErgebnisse`.

### M5 — Cross-source dedup broken by BA's city granularity (v: verified with fixture data)
`sources/arbeitsagentur.py:98-106` sets `city` to the full first `orten` string, e.g.
`"Taufkirchen, Kreis München"`, `"Poing bei München"` (both in `tests/fixtures/ba_search.json`).
`norm_city` splits on comma → `taufkirchen`, and does not strip `bei München` →
`poing bei muenchen`. The same opening listed by LinkedIn/Xing/Indeed carries the metro
city (`"München"` → `muenchen`). Verified: fingerprints differ and the fuzzy fallback is
blocked by the city-equality gate in `dedup.py:54` → one opening becomes two jobs across
sources. Fix: normalize BA city in the source (first comma part, strip `bei <Stadt>`/
`Kreis <Stadt>`).

### M6 — `profile init` always aborts on a fresh install (v: verified)
`cli.py:50` vs `cli.py:53-56`. `_ensure_data_dir` copies the default `profile.yaml` into
the data dir *before* the `profile_path.exists()` check, so the documented command
`stellenradar profile init --cv cv.pdf --wo Berlin` (README) always exits 1 demanding
`--force`. Verified: `profile.yaml` exists immediately after `_ensure_data_dir`.
Fix: do the exists-check before copying defaults, or skip copying `profile.yaml` for this
subcommand.

### M7 — `read_cv_text` crashes on a `cv_path` that is a directory (v: verified)
`util.py:71-72`. The escape guard and YAML-error handling are fine, but
`cv_path.read_text()` is unguarded: `cv_path: cv.d` (a directory) raises
`IsADirectoryError` — verified. This kills `run_once` (fatal run), the `rescore`/`assess-all`
CLIs, and every web route that scores. Fix: wrap in `try/except (OSError, UnicodeDecodeError)`
and return `""` with a warning, mirroring the yaml-read handling.

### M8 — BM25 keyword score inverts the LLM queue: title-only jobs outrank real matches (v: verified)
`matching/bm25.py:271-289`. `tokens = tokenize(job["title_norm"]) * 3 + tokenize(description)`:
title tokens are counted 3×, and the length normalization `len(tokens)/ideal_len` then
*penalizes* real descriptions (a 300-token description dilutes toward the ideal length).
Verified: a title-only job (empty description, capped at 50) scores **45.9–50.0** while a
real 300-token description matching every query token scores **13–17.5**. `pending_candidates`
orders the LLM queue by `keyword_score DESC`, so the LLM assesses title-only jobs before
jobs with real matching descriptions. The 2026-12-10 "perfect match reaches 100" property
still holds, but only for descriptions ≲ ideal length; realistic postings score far below
the old gate, which is now moot only because the Discord gate requires `llm_score IS NOT NULL`.
Fix: drop the `* 3` title weighting (or weight title tokens explicitly), and/or normalize
against a realistic reference length for BOTH ideal and job documents.

---

## LOW

### L1 — Zeitarbeit regex misses the most common compounds (v: verified)
`matching/blockers.py:18-20`. `\bzeitarbeit\b` does not match **Zeitarbeitsvertrag**;
`personaldienstleister` does not match **Personaldienstleistung** (both verified False).
With `block_zeitarbeit: true` (default), agency postings phrased with these compounds slip
through. Fix: `zeitarbeit\w*|personaldienstleistung\w*`.

### L2 — Salary blocker ignores a known-below-min `salary_min` (v: verified)
`matching/blockers.py:101` + `llm/assess.py` post side. Only `salary_max` is compared. A
posting with `salary_min=40000, salary_max=None` against `min_salary_eur=60000` is not
blocked (verified `[]`), even though the floor is provably below the minimum.

### L3 — LLM-filled salary can never be corrected (v: verified)
`llm/assess.py:88-99`. `_store_assessment` writes `salary_min = COALESCE(salary_min, ?)`:
the first value wins forever; a later, better assessment cannot overwrite a wrong salary,
and `pre_blockers` then keys off the stale number.

### L4 — `remote_only` does not block hybrid (v: verified; product question)
`matching/blockers.py:123-124`. Blocks only `remote == "onsite"`; a **hybrid** posting
passes. The field name says remote-only. Confirm intent or block hybrid.

### L5 — `extract_cv_text` PDF errors escape the CLI's handler (v: verified MRO)
`llm/profile_from_cv.py:34-38` + `cli.py:61-64`. `cli.py` catches `(ValueError, OSError)`,
but `pypdf.errors.PdfReadError` derives from `PyPdfError(Exception)`, not `ValueError`
(verified MRO). A corrupt/encrypted PDF in `stellenradar profile init --cv` produces a raw
traceback instead of `BadParameter`. The web route uses a broad `except Exception`, so only
the CLI is affected.

### L6 — Worst-case LLM time budget is unbounded per run (v: arithmetic)
`llm/client.py:54-59`. Per `chat_json`: 2 parse attempts × up to 3 SDK attempts
(`max_retries=2`) × `timeout_s=180` ≈ 18 min. With `concurrency: 2` and
`max_jobs_per_run: 50` against a hung-but-accepting endpoint, one run can occupy ~7.5 h
and overlap the next cron tick (`max_instances=1` skips, but the run still blocks).

### L7 — `excluded_title_keywords` is a bare substring match (v: verified)
`matching/blockers.py:92-94`. Keyword `test` blocks `latest cloud engineer`. User-configured,
so arguably intentional; `_term_pattern` (word-boundary) already exists in the same file.

### L8 — `rescore` leaves gone jobs stale (v: verified)
`matching/score.py:26`. `SELECT * FROM jobs WHERE status = 'active'` — gone jobs keep old
blocked_reasons/scores; the web "gone" tab shows scores computed against an older profile.

### L9 — JobSpy salary: `daily`/`weekly` intervals silently dropped (v: verified against installed jobspy 1.5.0)
`sources/jobspy_source.py:131`. `mult = {"yearly": 1, "monthly": 12, "hourly": 2080}.get(interval)`.
Installed jobspy maps Indeed `DAY`→`daily`, `WEEK`→`weekly` (`jobspy/indeed/constant.py:124-130`,
`jobspy/model.py:139` `annual_factor = {"hourly": 2080, "daily": 260, "weekly": 52, ...}`);
those rows get `salary_min/max = None` with no signal. Fix: add `"daily": 260, "weekly": 52`.

### L10 — JobSpy retry path double-counts `fetched` (v: mechanism verified)
`sources/jobspy_source.py:99-109`. On a site error the retry re-runs the whole site and
`pd.concat`s onto the partial first-run df. Indeed returns partial results *and* sets
`s.error` on failure (verified: `jobspy/indeed/__init__.py:85-91` appends to `job_list`
before `fail()`; `jobspy/__init__.py:145-148` copies `s.error` into `df.attrs["errors"]`),
so the same ids appear twice; `report.fetched` counts both copies. Postings are safe
(UNIQUE upsert), but run accounting overstates fetch volume.

### L11 — BA `MONATSGEHALT` ×12 is self-admittedly unverified (v: comment in code)
`sources/arbeitsagentur.py:115-119` carries `# unverified value; multiply by 12`. Fixtures
only contain `KEINE_ANGABEN`/`JAHRESGEHALT`, so nothing pins this down. One live check
recommended before trusting BA salary fields.

### L12 — BA `remote`: `False` collapses to `None` (v: verified)
`sources/arbeitsagentur.py:107-108`. `remote = True if remote_val else None` — "no home
office" and "field absent" become indistinguishable; `dedup.py:121` COALESCEs `None` away.

### L13 — Xing/stellenanzeigen: an all-seen full page breaks paging without setting `truncated` (v: code verified)
`sources/xing.py:117` (`or not new_cards`) and `sources/stellenanzeigen.py:127`
(`if not new_cards: break`): if the portal serves a page full of already-seen cards, the
crawl stops early with `truncated=False` → pipeline marks the source healthy → later-page
postings risk ghost-marking.

### L14 — BA detail path has zero happy-path test coverage (v: verified)
`tests/fixtures/ba_detail.json` exists but is referenced by no test (grep → NONE). The only
detail-endpoint tests mock HTTP 404, exercising only the failure branch. `fetch_details`
(`arbeitsagentur.py:139-149`) — base64 token construction and `stellenangebotsBeschreibung`
extraction — has no happy-path coverage. (Token encoding itself verified correct.)

### L15 — Lever silently skips non-list API responses (v: verified)
`sources/lever.py:41-42`. `if not isinstance(data, list): continue` — a renamed/removed
company slug returning a JSON error payload records nothing. The run can look fully healthy
while one board is dead. Fix: append a report error before `continue`.

### L16 — Xing: a single FlareSolverr blip kills the whole source for the run (v: verified)
`sources/xing.py:65-74`. The FlareSolverr POST uses a bare `httpx.post` with no retry
(unlike every other source, which goes through `get_with_retry`). One connection reset /
FlareSolverr restart → `_fail` → `_blocked` → the entire xing fetch and `enrich_pending` stop.

### L17 — `claim_run`'s rollback discards the stale-fail UPDATE (v: verified UNREACHABLE in practice)
`pipeline.py:61-63`. The stale-cutoff UPDATE opens an implicit transaction; when the INSERT
hits the unique index, `conn.rollback()` also undoes the stale-fail. In practice the partial
unique index `runs_single_running` allows only ONE running row, so a stale row and a fresh
row cannot coexist — the UPDATE either matches the single stale row (INSERT then succeeds,
UPDATE committed) or matches nothing (rollback discards nothing). Self-healing either way;
noting for completeness. Fix if desired: commit the UPDATE before the INSERT attempt.

### L18 — `notify_new` commits only at the very end (v: verified)
`notify/discord.py:91-109`. Chunks post to Discord as the loop proceeds, but `notified_at`
is written in one final commit (verified: single commit after the loop). An unexpected
exception mid-loop loses all marks: jobs already posted get re-notified next run (duplicate
embeds). Fix: commit per chunk after each successful post.

### L19 — `schedule.cron` is never validated at load (v: verified)
`config.py`. An invalid crontab passes `load_config` (verified: `cron: 'not a cron'`
accepted) and crashes at server startup when `CronTrigger.from_crontab` parses it
(verified: raises `ValueError`). `Location.umkreis_km`/`SearchQuery.umkreis_km` also accept
negative radii. Fix: validate with `CronTrigger.from_crontab` in a field validator; add
`ge=1` to the radii.

### L20 — `stats["repost"]` is dead-computed then overwritten (v: verified)
`pipeline.py:170` vs `pipeline.py:221`. The upsert loop accumulates `"repost"` results into
`stats`, but line 221 unconditionally replaces it with the `SUM(repost_count)` delta from
`recount_reposts` — two different metrics that can disagree; the CLI always shows the latter.

### L21 — `load_profile` on a non-mapping YAML raises a raw `ValidationError` (v: verified)
`profile.py:88-95`. A list/scalar `profile.yaml` crashes `cli run`/`rescore`/web with an
opaque pydantic message. `read_cv_text` got the non-dict guard (`util.py:58-60`) but
`load_profile` did not. Fix: same `isinstance(raw, dict)` guard naming the file.

### L22 — `min_score` filter input renders `value="None"` (v: verified in rendered HTML)
`web/templates/index.html:20`. `value="{{ filters.min_score }}"` renders the literal string
`None` when the filter is None (verified in live HTML). `job_table.html:29-31` handles this
correctly (`'' if filters.min_score is none`), so it's an inconsistent defect. Functional
impact limited (browsers show an empty number input; submitting sends `""`→None), but it's
a real template bug on the primary page. Fix: `value="{{ '' if filters.min_score is none else filters.min_score }}"`.

### L23 — A hand-edited invalid `profile.yaml` 500s job detail and can crash startup (v: reproduced by agent)
`web/app.py:349` (`job_detail` → `util.load_profile`) and `app.py:235` (lifespan orphan-repair).
`load_profile` raises `ValidationError` on a semantically invalid profile (e.g.
`seniority: [bogus]`); `job_detail` doesn't catch it → 500 on every `/jobs/{id}`; in
lifespan the rescore path raises during startup → server fails to boot. The `/profile` UI
validates before writing, so this requires a hand edit. Fix: catch `ValidationError` in
both paths (treat as "no profile" / skip rescore with a warning).

### L24 — Search `q` doesn't escape LIKE wildcards (v: verified via real route)
`web/app.py:75-76`. `LIKE ?` with `%{q}%`, no `ESCAPE` clause. Verified through TestClient:
`q=%` matches everything, `q=alph_` matches "Alpha Engine". Fix: add `ESCAPE '\'` and escape
`%`/`_`/`\` in `q`.

### L25 — `partials/llm_not_configured.html` misused as a generic error partial (v: verified)
`web/app.py:343,412,418,461,564,599,604,640`. Rendered for "Job not found" (404), "Invalid
stage" (400), "profile.yaml missing", etc. For a non-HTMX navigation the user gets a bare
`<p>` with no page layout. Cosmetic; rename to a generic `error.html`.

### L26 — No CSRF protection on state-changing POSTs (v: reasoned; low impact)
All mutations are POST but there is no CSRF token. Behind Caddy basic-auth, a browser caches
credentials per realm, so a cross-origin simple form POST could mutate state. Single-user
self-hosted tool with low-impact actions; worth a token or SameSite check if ever exposed
beyond localhost.

### L27 — Batch progress `total` computed before the lock (v: reasoned; cosmetic)
`web/app.py:503` computes `total` before acquiring `_batch_lock` (:508); the worker
recomputes candidates (:527). A concurrent scheduled run can make `done` exceed `total`
(the `<progress>` element clamps display). Harmless.

### L28 — README vs `.env.example`: FLARESOLVERR_URL guidance contradicts itself (v: verified)
`README.md` says `.env` needs `FLARESOLVERR_URL` (needed for xing); `.env.example` says do
not set it under compose (compose injects `http://flaresolverr:8191`). A user following the
README inside a compose deployment may set `http://localhost:8191`, which is wrong inside
the container network. Doc inconsistency, not a code bug.

### L29 — `depends_on: flaresolverr` without health condition (v: verified)
`docker-compose.yml`. FlareSolverr (Selenium-backed) can take >30 s to become ready; the
first run at container start may hit connection-refused on xing. The app degrades
gracefully (error recorded), so transient noise only. The Dockerfile defines a HEALTHCHECK
compose never uses.

---

## Suspected / needs live confirmation (not independently verifiable offline)

- **LinkedIn 429 root cause** (`sources/linkedin.py:34-36,63-85`): `MAX_ATTEMPTS=5` with
  `RETRY_SLEEP=(1.5,3.5)` gives a ~7–17 s retry window on the same IP (guest-API throttling
  is IP-based; `proxies` empty by default). LinkedIn 429 cooldowns last minutes, so
  exhaustion is the expected outcome. No backoff escalation, no `Retry-After` handling
  (unlike `base.get_with_retry`). Fix direction: escalating delays or honor `Retry-After`.
- **BA path issues**: M4 (size-cap early stop), L14 (untested detail path), and a suspected
  User-Agent cause: `sources/base.py:73` sends `StellenRadar/0.1` to the BA gateway; the
  community-maintained spec's own example mimics the iOS app UA, and the backend "may
  inspect or restrict requests based on the User-Agent header". Cheapest experiment: send
  the mobile-app UA for BA requests.
- **Hidden Indeed errors**: per-site errors ARE surfaced (verified against installed jobspy
  1.5.0: `df.attrs["errors"]` → `report.errors`). What remains hidden is *per-job* drops
  inside jobspy's Indeed scraper (`jobspy/indeed/__init__.py:89-91` logs
  `"skipping job: {e}"`), silenced by `verbose=0`. Root cause is jobspy's design, not an
  adapter bug.
- **Descriptions < 200 chars not scraped**: no source-side bug found. The 200-char gate is
  deliberate pipeline policy (`models.py:11`, used for LLM candidacy and dedup); enrichment
  is keyed on `description = ''`, not length. Config/policy, not a defect.

## Verified clean (checked, no defect)

- **2026-12-10 fixes**: migration atomicity (BEGIN IMMEDIATE, re-read user_version, rollback
  on BaseException, `_statements` avoids executescript's implicit COMMIT) — correct; run lock
  (`runs_single_running` + `claim_run` IntegrityError→`RunInProgress`) — correct, verified
  cross-process; orphaned-run repair wired into lifespan with rescore.
- **XSS**: Starlette Jinja2Templates autoescape on; the only `|safe` is `description_html`
  from `MarkdownIt("commonmark", {"html": False})` — raw HTML escaped, `javascript:`/`data:`
  links refused by markdown-it's validateLink.
- **Scheduler**: cron timezone from config, `max_instances=1`, `coalesce=True`,
  `replace_existing=True`; overlapping runs prevented by the atomic unique index.
- **HTMX target/swap**: board (`#board`) and detail (`#job-detail`) forms match the server's
  `HX-Target` check; `hx-select` + `outerHTML` consistent. The 2026-12-10 C3 fix landed.
- **Upload path traversal**: extension whitelist + fixed destination filenames; 10 MB cap
  enforced while streaming.
- **Ops**: every third-party import covered by a pyproject dependency; Dockerfile two-stage
  `uv sync --frozen` correct; wheel contains defaults/templates/static; `uv lock --check`
  passes; Caddy `$$`-doubling and bcrypt case-patterns verified correct; defaults/config.yaml
  validates against config.py with zero silently-ignored keys; README CLI table matches
  `cli.py` exactly.
- **BeautifulSoup**: all 8 call sites use the stdlib `html.parser` (no html5lib/lxml
  dependency needed).
- **`assessments.attempts` column** (migration 3): dead schema — commit `75fb4d5`
  deliberately removed every read/write; persistent failures retry forever on purpose,
  pinned by `tests/test_assess.py:50-73`. Not a regression; cleanup-worthy only.
- **`_find_job_match`**, **`recount_reposts`**, **`mark_gone`** healthy-source gating,
  **`get_with_retry`** Retry-After handling, **`chat_json`** retry/think-strip/JSON-extraction,
  **`_deep_merge`** immutability, **`_in_parens`** edge cases, **`pending_candidates`** 0/None
  semantics, **`normalize.py`** city/company/title/fingerprint normalizers (traced step by
  step on edge inputs) — all correct.

## Test state

192 passed before the review; 192 passed after (no repo files modified).