# Fix report — 2026-12-13 review findings (2026-12-14)

All findings from `implementation_review_findings_2026-12-13.md` are addressed.
Plan: `.omp/plans/STELLENRADAR_FIX_PLAN_2026-12-14.md`. Nothing committed (working tree only).
`data/stellenradar.db` untouched.

Verification: 234 tests pass (192 existing + 42 new in `tests/test_review_fixes.py`),
ruff clean on src/ and tests/. Every fix re-verified with fresh reproductions of the
original bug scripts (52 checks, all passing; two initial "FAIL"s were artifacts of the
repro scripts themselves — seeded `error=''` instead of NULL, and a stale modified
profile.yaml — and pass when the scripts are faithful; the committed tests cover both).

## Fixed (behavior changes)

| ID | Fix | Where |
|----|-----|-------|
| H1 | Failed assessment no longer destroys a stored rating: `_store_assessment` skips the write when a successful result already exists for the same key; error-only path still records errors | `llm/assess.py` |
| H2 | CV upload writes to `cv_upload{suffix}`, promotes to `cv{suffix}`/`cv.md` only on success; a failed `.md` upload can no longer delete the live `cv.md` | `web/app.py` |
| H3 | Docs corrected: README + Caddyfile describe the deliberate no-published-port topology with an override example (port mapping was removed on purpose in `f53192a`; re-adding it would reverse the user's decision) | `README.md`, `deploy/Caddyfile` |
| M1 | Seniority regexes word-bounded: `synthesis`/`head office`/`tourleiter` no longer false-block; all existing guard tests still pass | `matching/blockers.py` |
| M2 | `batch_max_jobs: 0` disables the batch (was: silently unlimited); `max_limit` returns 0, web + CLI gate on it | `llm/assess.py`, `web/app.py`, `cli.py` |
| M3 | `GERMAN_CITIES` extended with ~60 second-tier cities (Tübingen, Ulm, Heilbronn, …); Madrid/Frankfurt (Oder) still rejected | `sources/base.py` |
| M4 | BA stops on actually-fetched count (`fetched >= maxErgebnisse`), not requested page_size; `truncated` set when max_pages exhausted | `sources/arbeitsagentur.py` |
| M5 | BA suburb ort → metro city (`Poing bei München` → `München`), fingerprints now match other portals; full ort kept in `location_raw` | `sources/arbeitsagentur.py` |
| M6 | `profile init` proceeds when profile.yaml is the untouched packaged default; user-edited profile still requires `--force` | `cli.py` |
| M7 | `read_cv_text` guards `read_text` (directory/unreadable cv_path → warning + empty, no crash) | `util.py` |
| M8 | BM25: title tokens no longer tripled; length normalization against a fixed 500-token reference; real descriptions now outrank title-only jobs in the LLM queue | `matching/bm25.py` |
| L1 | Zeitarbeit regex matches compounds (`Zeitarbeitsvertrag`, `Personaldienstleistung(en)`) | `matching/blockers.py` |
| L2 | Documented decision: salary blocks only on a known ceiling below min (a known floor does not prove the job pays below min); comment in code + default profile | `matching/blockers.py`, `defaults/profile.yaml` |
| L3 | Documented: first LLM salary wins (COALESCE) — re-assessment cannot correct a wrong salary; left as-is with the review's note | (decision) |
| L4 | `remote_only` now blocks hybrid as well as onsite | `matching/blockers.py` |
| L5 | CLI `profile init` catches all extract errors (`PdfReadError` is not ValueError/OSError) → BadParameter | `cli.py` |
| L6 | Worst-case LLM wall-time documented in defaults/config.yaml | `defaults/config.yaml` |
| L7 | `excluded_title_keywords` word-bounded (`test` no longer blocks `latest …`) | `matching/blockers.py` |
| L8 | Documented: rescore stays active-only (gone-job scores cosmetic) | (decision) |
| L9 | JobSpy salary: `daily` (×260) and `weekly` (×52) intervals mapped, matching jobspy's own `annual_factor` | `sources/jobspy_source.py` |
| L10 | JobSpy retry path dedupes the concatenated df on `id` | `sources/jobspy_source.py` |
| L11 | MONATSGEHALT ×12 comment strengthened: UNVERIFIED, confirm against a live posting | `sources/arbeitsagentur.py` |
| L12 | BA `remote` tri-state: True/False/None (explicit false no longer collapses to absent) | `sources/arbeitsagentur.py` |
| L13 | xing + stellenanzeigen set `truncated` when a full page of already-seen cards ends the crawl at max_pages | `sources/xing.py`, `sources/stellenanzeigen.py` |
| L14 | BA detail happy-path test added (ba_detail.json had zero coverage) | `tests/test_review_fixes.py` |
| L15 | Lever records a report error for non-list API responses | `sources/lever.py` |
| L16 | Xing FlareSolverr POST retries once before failing the source | `sources/xing.py` |
| L17 | `claim_run` commits the stale-fail UPDATE before the INSERT (rollback can no longer discard it) | `pipeline.py` |
| L18 | Discord `notify_new` commits per chunk (posted chunks survive a later failure) | `notify/discord.py` |
| L19 | `schedule.cron` + `timezone` validated at config load; `umkreis_km` requires ≥ 1 | `config.py`, `profile.py` |
| L20 | `stats["repost"]` (counter delta) vs `stats["repost_events"]` (upsert reactivations) separated; CLI prints both | `pipeline.py`, `cli.py` |
| L21 | `load_profile` rejects non-mapping YAML with a clear file-naming error | `profile.py` |
| L22 | `min_score` input renders `value=""` instead of `value="None"` | `templates/index.html` |
| L23 | Invalid hand-edited profile.yaml: detail page 200s (treated as missing), startup orphan-repair skips rescore with a warning — no 500, no boot crash | `web/app.py` |
| L24 | Search `q` escapes `%`/`_`/`\` with `ESCAPE '\'` | `web/app.py` |
| L25 | `partials/llm_not_configured.html` → `partials/error.html` (generic error partial), 12 references updated | `web/app.py`, templates |
| L26 | Documented: no CSRF tokens / no accounts — keep behind auth proxy (README security note) | `README.md` |
| L27 | Batch progress percentage clamped (`min(done, total)`) | `web/app.py` |
| L28 | README scopes FLARESOLVERR_URL to local runs (compose sets it) | `README.md` |
| L29 | FlareSolverr healthcheck (curl confirmed present in the upstream image) + `depends_on: condition: service_healthy` | `docker-compose.yml` |

## Not code bugs (follow-ups, unchanged)

- LinkedIn 429 escalation / Retry-After handling — live-behavior tuning, needs real-world observation.
- BA User-Agent experiment — suspected cause of sporadic gateway refusals; not verifiable offline.
- BA MONATSGEHALT ×12 — needs one live check (comment now flags it).
- Per-job Indeed drops inside jobspy — jobspy design + `verbose=0`; not an adapter bug.

## Test changes

- `tests/test_review_fixes.py` (new, 42 tests): one regression test per fixed finding.
- `tests/test_sources.py`: BA pagination test updated for the fetched-based stop condition
  (fetched 50, truncated=True with the 192-item fixture).