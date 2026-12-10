# StellenRadar — Full Code Review (2026-12-10)

Method: 7 parallel reviewer agents (slices: API/ATS sources, scrapers, matching+LLM,
dedup/ghost/normalize, web UI, core db/pipeline/cli/config, ops/tests) + independent
inline pass over db/pipeline/models/cli/config/util/notify/discord. Working tree
reviewed as-is (uncommitted changes included). Every finding below was verified
against code on disk; the four CRITICAL/HIGH items marked (v) were re-verified
independently by execution.

Total: ~70 distinct findings — 4 CRITICAL, 8 HIGH, ~30 MEDIUM, ~28 LOW.

---

## CRITICAL / HIGH

### C1 — BM25 length normalization makes the Discord gate nearly unreachable (v)
`matching/bm25.py:271,281` — `ideal_len = 3 * len(set(query))` is 9 for a 3-token
query, but real job descriptions are 300–4000 tokens. The saturation denominator
`k1*(1-b+b*len/ideal_len)` reaches 40–120, collapsing keyword scores.
Independently measured with `data/profile.yaml` (39 query tokens):
- 2210-char description with heavy profile overlap: kw=31.3 → final with perfect
  LLM (100) = **79.4** vs gate 75 — passes by 4 points.
- 540-char description: kw=29.4 → 78.8.
- Short/typical postings: kw=10.9–16 → final **73.3–74.8 < 75** even with a perfect
  LLM score.
So any job whose description is shorter than ~2k chars, or whose wording deviates
from the profile, is silently never notified regardless of LLM quality — the
docstring's "a perfect match reaches 100" only holds for <100-char descriptions.
Fix: normalize against a realistic reference length (corpus-mean token count or a
constant like 500) used for BOTH the ideal document and job documents.

### C2 — `html_to_md` regression corrupts all Greenhouse descriptions (v)
`normalize.py:160-165` — the patch removed `html.unescape` before `_markdownify`
on the premise that "markdownify unescapes HTML entities itself". False for
Greenhouse: its boards API delivers `content` as entity-escaped HTML
(`&lt;h2&gt;…`), verified live against all 4 configured boards (28/28 jobs).
Verified by execution: escaped input now round-trips to literal tag text
(`'<h2>About the opportunity</h2>…'` instead of `'## About the opportunity'`).
Stored descriptions are tag soup; `job_detail.html:70` renders them `|safe` with
`html: False`, so users see literal `<h2>`/`<p>`; BM25 and dedup ingest tag noise.
Lever/Personio/scrapers unaffected (they pass real HTML). The patch's own test only
covers a synthetic double-escape case and hides this.
Fix: `html_to_md(html.unescape(...))` at the Greenhouse call site
(`greenhouse.py:66`), or restore unescape inside `html_to_md`.

### C3 — Job detail HTMX forms target a permanently-empty div: UI never updates (v)
`web/templates/job_detail.html:77,88,93` + `web/app.py:384-391` — the stage/notes/hide
forms use `hx-target="#job-detail-actions" hx-swap="outerHTML"`, and the server
re-renders the FULL detail page (`_render_detail` → `job_detail`). htmx selects only
the `#job-detail-actions` subtree of the response — which is an empty div
(job_detail.html:125). Net effect after "Set stage", "Save notes", "Hide/Unhide":
the write happens server-side but nothing visible changes until a manual reload.
(The board form works because it pairs `hx-target` with `hx-select`; the detail
forms have no `hx-select`.)
Fix: give the forms an `hx-select` for the changed block, or drop the hx-* attrs and
let the full-page response replace the document.

### C4 — Batch "Assess all" can poll forever with the button stuck disabled (v)
`web/app.py:469-489` — in `_worker`, `conn = get_conn()` sits outside the try that
resets `_batch["running"]`. If `sqlite3.connect`/`db.migrate` raises (e.g. DB locked
past busy_timeout), `running` is never reset: the `hx-trigger="every 2s"` progress
poll loops forever and the click-disabled "Assess all" button is never re-enabled.
Additionally `assess_all` does not catch per-job exceptions from
`_build_messages`/`_store_assessment` (llm/assess.py:234-239), so one corrupt row
kills the whole batch after the UI already reported it started.
Fix: wrap the entire worker body (including `get_conn`) in try/finally resetting
`running`; surface failure in the progress partial; catch per-job errors in the loop.

### H1 — `assess_job` skips rescore/commit on uncaught exceptions
`web/app.py:427-429` — `assess_one` catches only `LLMOutputError`,
`openai.APIError`, `openai.APIConnectionError`. Any other exception (IndexError on
empty `choices`, DB error in `_store_assessment`) escapes: bare 500 into the HTMX
swap, and the `rescore` + `commit` post-condition silently does not happen.
Fix: broaden the except; always run rescore+commit in `finally`.

### H2 — Migrations are not atomic; a mid-script failure bricks every connection
`db.py:85-91` — `executescript` auto-commits each statement and does not roll back
on error, while `PRAGMA user_version` only updates after the whole script succeeds.
A crash mid-migration leaves schema partially applied with the old version; the
retry re-runs migration 1's `ALTER TABLE … ADD COLUMN` → "duplicate column name" →
`util.get_conn()` calls `migrate()` on EVERY entry point, so every CLI command and
web request dies until manual `PRAGMA user_version` surgery.
Fix: run scripts statement-by-statement in one explicit transaction, or make them
idempotent.

### H3 — Concurrent runs pass `_has_running` and double-fetch everything
`pipeline.py:56-61` — check-then-act SELECT+INSERT with no atomicity. A CLI run
overlapping the APScheduler fire (the web pre-check only covers web-triggered runs)
can have both processes insert 'running' rows: doubled request volume against
rate-limit-aggressive portals (LinkedIn 429-bans, Indeed throttles) and SQLite
writer contention producing "database is locked" partial runs.
Fix: partial unique index `CREATE UNIQUE INDEX runs_active ON runs(status) WHERE
status='running'`; let the INSERT fail as the lock.

### H4 — Container runs as root; bind-mounted DB files become root-owned
`Dockerfile` — no `USER` directive, no `HEALTHCHECK` (compose has none either).
With `./data:/data` bind-mounted from a host user-owned dir, the root process
creates `stellenradar.db`/WAL files root-owned on the host; a hung uvicorn is never
restarted (`restart: unless-stopped` reacts only to exit).
Fix: non-root `USER` + healthcheck.

---

## MEDIUM — data correctness

### M1 — `read_cv_text` crashes on malformed/non-dict profile.yaml
`util.py:50-58` — catches only `(OSError, ValueError, KeyError)`; `yaml.YAMLError`
(ParserError is not a ValueError) and `ConstructorError` escape and crash every
caller (pipeline.py:164, cli.py:187/220, five web routes). A list/scalar document
passes `or {}` and makes `raw.get` raise `AttributeError`. Fix: catch `yaml.YAMLError`,
guard `isinstance(raw, dict)`.

### M2 — City normalization: region qualifiers stripped AFTER alias lookup
`normalize.py:136-145` — `_CITY_ALIASES.get` runs before the region-parenthetical
strip: `norm_city("Munich (Oberbayern)") == "munich"` but `norm_city("München") ==
"muenchen"`. Same for "Cologne (North rhine-westphalia)" vs "koeln". Such postings
get a different fingerprint than their German spellings → duplicate `jobs` rows,
broken city matching. Fix: strip region parens before alias lookup, re-apply alias.

### M3 — "an der" stripping merges Frankfurt (Oder) with Frankfurt am Main
`normalize.py:139-140` — `re.sub(r"\s+an der \w[\w\s-]*$", …)` turns
"Frankfurt an der Oder" into "frankfurt", colliding with Frankfurt am Main: two
distinct cities silently share one jobs row, and the Oder posting then fails the
city check against the am-Main job. Fix: restrict to `\s+an der oder$`.

### M4 — `llm.max_jobs_per_run: 0` means "assess everything"
`config.py:135` + `llm/assess.py:140,209` — the falsy-limit convention "0 =
unlimited" is inverted from the setting's name: a user setting 0 to stop per-run
LLM assessment gets an uncapped batch (unbounded token spend) on every cron run.
Fix: treat 0 as "none" for this setting, or `ge=1` + `llm.enabled`.

### M5 — Permanently failing jobs re-assessed every run forever
`llm/assess.py:135-137` — `pending_candidates` excludes only rows with
`error IS NULL`; jobs whose assessment always fails (truncation, 4xx from servers
rejecting `response_format`, schema drift) are reselected every run, consume
`max_jobs_per_run` slots, cost 2 LLM calls each. ≥50 such jobs → zero progress,
~300 wasted calls/day. Same pattern for BA/karriere_bw detail fetches
(pipeline.py:113-116 + arbeitsagentur.py:145-148, karriere_bw.py:112-114): the
`desc_attempts` counter is wired only into the three scrapers, so a 404 detail page
is retried every run forever and the job stays description-less (never LLM-assessed).
Fix: attempt budgets for both paths.

### M6 — LLM truncation (`finish_reason == "length"`) ignored
`llm/client.py:16,107,132-137` — `_THINK_RE` only strips complete think pairs and
the first-`{`/last-`}` slice assumes complete JSON; truncated output → guaranteed
retry failure with the identical prompt. For `chat_text` (cover letters) there is no
JSON check at all: a truncated letter is persisted as if complete.
Fix: inspect `finish_reason`; on "length" treat as non-retryable.

### M7 — `resp.choices[0]` IndexError escapes callers' catch sets
`llm/client.py:107` — some OpenAI-compatible servers return HTTP 200 with
`choices: []`. The IndexError propagates through `future.result()` in a batch,
kills the whole LLM phase mid-write, and is a 500 in the web path.
Fix: guard `choices`, or catch `openai.OpenAIError` (SDK base).

### M8 — Stale assessments survive description replacement
`llm/assess.py:71-78` + `dedup.py:116-126` — assessments are deleted only when the
description crosses the 200-char threshold; when a repost attaches a longer but
different description, the old `fit_score`/`summary`/`post_blockers` verdict keep
flowing into rescore and Discord notifications against text the model never saw.

### M9 — Salary fields have no unit contract in the LLM schema
`blockers.py:114-117`, `assess.py:33-34`, `prompts.py:20` — nothing tells the model
salaries are yearly gross EUR. "3.500 € monatlich" can come back as `3500` and
hard-block a job at `min_salary_eur: 60000`. Fix: field descriptions + one prompt line.

### M10 — `\bleitung\b` regression drops German compound titles
`blockers.py:25` (working-tree change) — `teamleitung`, `abteilungsleitung`,
`geschäftsleitung`, `projektleitung` no longer match, so Teamleitung titles are no
longer hard-blocked for mid/senior profiles; they fall through to the LLM. The
change correctly fixed `einleitung`/`ableitung` false positives.
Fix: `leitung\b` with negative lookbehind for `ein|able`, or a compound allowlist.

### M11 — Agency matching is raw substring
`blockers.py:12,62` — verified blocks: "Haystack Analytics" (via `hays`),
"Carwash" (via `arwa`), "Gulpsound" (via `gulp`) — legitimate companies permanently
excluded. Conversely `"dis ag"` can never match because `norm_company` strips the
legal form `ag`. Fix: word-boundary regex per agency; match raw pre-normalized name.

### M12 — `must_have` terms containing ß never match
`blockers.py:34,73-76` — haystack is `.casefold()`ed (`straße`→`strasse`) but the
pattern uses `re.IGNORECASE` only; Python does not fold ß↔ss, so
`must_have: ["straße"]`-style entries silently block every job.

### M13 — Xing `datePosted` never reaches `jobs.first_posted_at`
`sources/xing.py:159-161` — enrich writes only `postings.posted_at`; consumers
(`ghost_eval` age scoring ghost.py:90-92, web "First posted"/`_open_days`) read
`jobs.first_posted_at`, which stays NULL forever for xing jobs. Ghost scoring
underestimates age (stale jobs evade ghost flags); UI shows "—".
Fix: also `UPDATE jobs SET first_posted_at = MIN(first_posted_at, ?)`.

### M14 — Xing/stellenanzeigen max_pages truncation is silent; source stays "healthy"
`xing.py:100-119`, `stellenanzeigen.py:92-109` — the paging loop ends without error
when the last crawled page was full, so the source counts as healthy and postings
rotating beyond the window are never seen → wrongly marked `gone` after 45 days.
karriere_bw.py:74 does this check correctly; the two scrapers omit it.

### M15 — A broken scraper parser is invisible: `fetched>0, yielded=0` raises nothing
`pipeline.py:138-140` — if a selector regresses, every run yields 0 postings with
fetched>0 and no errors: the "0 items fetched" warning never fires, the source stays
healthy, and after the ghost window its postings are marked gone. The CLI prints
per_source but the web Runs page explicitly excludes it (app.py:642 filters
`k != "per_source"`). Most likely real-world "scraper quietly died" scenario.
Fix: warn when `fetched > 0 and yielded == 0`; render per_source warnings in the UI.

### M16 — Every non-200 from stellenanzeigen is mislabeled "blocked by Cloudflare"
`stellenanzeigen.py:72-79` — a transient 500/503, a 429, or a 404 on a deleted
posting's detail page all set `_blocked = True`, halting the whole enrich batch and
blaming Cloudflare. No retry at all (linkedin has 429 backoff).

### M17 — stellenanzeigen slug-tail fallback produces a different id than data-jobid
`stellenanzeigen.py:40,190-196` — `_SLUG_ID` on `…-nordhorn-16428433/` captures
`nordhorn-16428433` while `data-jobid` is `16428433`. If `data-jobid` goes missing
for some cards, the same job yields two source_ids → duplicate postings, broken
UNIQUE dedup, skewed repost counts. The test covers only the data-jobid path.

### M18 — `trigger_run` pre-check races; manual run silently no-ops
`web/app.py:650-676` — SELECT-then-INSERT is not atomic: two rapid "Run now" clicks
(or one coinciding with cron) both spawn threads; the loser's `RunInProgress` is
caught and logged only — user saw "Run started" for both. Fix: do the INSERT in the
request thread, or serialize with a lock like `_batch_lock`.

### M19 — `min_score=nan` sticks in the UI forever
`web/app.py:132-136` — `float("nan")` parses; SQLite comparisons against NaN are
always false → zero rows; pagination links embed `min_score=nan` and
`hx-push-url` keeps the broken URL. Fix: reject non-finite values.

### M20 — Unbounded `page` param → OverflowError/500
`web/app.py:151-157` — `_parse_page` clamps low only; `?page=999999999999…` overflows
the SQLite INTEGER binding (unhandled OverflowError → 500; reproduced). Docstring
promises clamping it does not deliver.

### M21 — Cron trigger ignores `schedule.timezone`
`web/app.py:200-203` — `CronTrigger.from_crontab(cron)` without `timezone=` falls
back to the machine-local zone (verified: with `TZ=America/New_York` the trigger
uses it). APScheduler injects the scheduler zone only for *string* triggers.
`schedule.timezone` is silently inert outside Docker (compose sets TZ as a mask).
Fix: `CronTrigger.from_crontab(cfg.schedule.cron, timezone=cfg.schedule.timezone)`.

### M22 — `upload_cv` blocks the event loop for minutes
`web/app.py:708,740-746` — `async def` endpoint runs synchronous pypdf extraction
(up to 10 MB) and a synchronous openai call (timeout 180 s, retries) on the event
loop thread: every other request freezes up to ~6 min. All other endpoints are
`def` (threadpool). Fix: make it `def` or `anyio.to_thread.run_sync`.

### M23 — `show_ghost` hidden input makes the checkbox uncheckable
`web/templates/index.html:38-39` — hidden `show_ghost=0` + checked box `show_ghost=1`
both submit; `_parse_filters`' flag logic sees the "1" → once checked, no form state
unchecks it. Only URL editing recovers. Drop the hidden input.

### M24 — Orphaned 'running' rows block runs for 2h after container kill
`pipeline.py:26,37-42` + `web/app.py:214` — `shutdown(wait=False)` does not
interrupt running jobs (verified against APScheduler 3.11.3 source). If the
container is killed mid-run (compose down, OOM), the 'running' row stays; every
subsequent run — scheduled or manual — is refused for `RUN_STALE_HOURS=2`.

### M25 — pandas undeclared direct dependency
`sources/jobspy_source.py:16` — module-level `import pandas` but pandas is absent
from pyproject; only transitive via python-jobspy. Any jobspy release dropping it
breaks the import with no declared contract.

---

## LOW (selected)

- `pipeline.py:84` — per-run `httpx.Client` never closed (GC-reclaimed; sloppy for
  the daemon).
- `pipeline.py:94-95` — unknown `--source` names silently dropped: typo → empty run
  recorded as `status='ok'`.
- `pipeline.py:199-207` — fatal-run handler overwrites errors_json with a fixed
  string, discarding accumulated per_source/errors diagnostics.
- `cli.py:162-169` — `run` exits 0 when status='partial' (sources failed);
  `test-llm` exits 0 on `ok=false` (cli.py:117). Breaks cron/CI wrappers.
- `models.py:35` — `Posting.is_agency` dead: every source passes None, no consumer.
- `normalize.py`/`sources/base.py:104-109` — `is_germany` whole-string fallback is
  dead code with a factually wrong comment (brute-forced: zero inputs change the
  result).
- `bm25.py:226,233` — tokenizer drops single-char tokens (`c` the language);
  hyphenated STOPWORDS entries ("full-time") can never be produced.
- `bm25.py:271-281` — duplicate query tokens double-counted; ideal_len uses
  `set(query)` but the ideal document uses the full query (desync measured:
  71.8 → 65.8 for the same doc after adding a redundant title).
- `blockers.py:46` — paren heuristic counts ANY earlier `(` and later `)`, not the
  enclosing pair; seniority misclassified in unusual titles.
- `assess.py` / `cover_letter.py:44-47` — regenerating a cover letter silently
  overwrites a manually saved one (unconditional `persist_cover_letter`).
- `xing.py:190` — title double-unescaped (`get_text()` already decodes), the exact
  pattern the same patch removed from `html_to_md`; corrupts fingerprints for
  entity-containing titles.
- `stellenanzeigen.py:111-121` — enrich backlog warning exists only in xing; the
  starvation fix's visibility component is incomplete across the three scrapers
  (ordering itself verified correct in all three: linkedin.py:178, xing.py:130,
  stellenanzeigen.py:117).
- `karriere_bw.py:105-118` — no attempt cap on detail fetches; first-run failure
  discards the usable listing summary (description set to "").
- `web/app.py:678-686` — `draft` query param dead; `/profile` GET always shows an
  empty draft box.
- `web/app.py:51-58` — `_open_days` string-`min()` across differing timestamp
  offsets/precisions (off-by-hours display).
- `web/app.py:689-703` — `/profile` writes raw text after validating the parsed
  dict; `write_text` failure after validation returns an inconsistent state.
- `config.py:175-184` — non-mapping config.yaml produces an opaque pydantic error.
- `pyproject.toml:16` — `rank-bm25` declared and locked but never imported.
- `README.md:28` — `FLARESOLVERR_URL` missing from the env list though
  `.env.example` ships it and xing needs it.
- `.dockerignore` — `tests/` not excluded (~700 KB of fixtures in the image).
- `Dockerfile` — root user + no healthcheck (see H4).
- Tests: no coverage of scheduler wiring (where M21 hides), `db.migrate`, or
  `run_once` end-to-end; the `test_html_to_md_does_not_double_unescape` test
  actively hides C2.

## Verified clean (no findings)

- SQL: all queries parameterized; the only f-string SQL uses fixed literals.
- XSS: single `|safe` fed by MarkdownIt with `html: False` (tested: no
  `javascript:`/`data:` links); everything else autoescaped; `exc!r` interpolated
  safely.
- Auth/CSRF: out of scope by design (127.0.0.1 bind, reverse proxy per plan).
- `get_with_retry` (base.py:56-87): bounded loop, Retry-After capped, no infinite
  spin (simulated).
- BA source: pagination verified against the live API (no off-by-one, no infinite
  loop); detail token and `veroeffentlicht_seit` (days) semantics confirmed live.
- Personio: defusedxml guards verified; lever `eu:` routing verified live.
- JobSpy adapter: matches installed jobspy 1.5.0 contract (kwargs, errors/warnings
  attrs, salary multipliers).
- LLM client: `extra_body`/`chat_template_kwargs` merge correct; API key handling
  clean; error classification covers the SDK hierarchy except the IndexError case.
- Ghost state machine: multi-opening, cross-source, scraper-exclusion, cutoff
  comparison all verified correct.
- `read_cv_text` path-traversal guard correct (absolute, `../`, symlink escapes).
- No secrets committed; all YAML configs validate; wheel ships defaults/templates/
  static; every README CLI command exists; 138 tests pass.

## Suggested fix order

1. C1 (BM25 gate) + C2 (Greenhouse escaping) — both silently break the product's
   core value (notifications, readable descriptions).
2. C3 + C4 + H1 — the web UI's write paths currently lie to the user.
3. H2 + H3 — migration atomicity and the single-run lock; cheap and prevent
   bricking/double-fetch.
4. M5 + M6 + M7 — stop the retry-starvation and truncation loops before they burn
   tokens on every cron cycle.
5. M2/M3 (city normalization) — data already in the DB may need a re-normalize pass
   after the fix.
6. H4 (Docker hardening) and the rest of MEDIUM.