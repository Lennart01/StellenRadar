# StellenRadar: implementation plan

## Context
Build StellenRadar, a self-hosted Python tool for tracking jobs in Germany, in the currently empty repo `/Users/lkrauch/privat/bewerbung/StellenRadar`. It takes these ideas from JobSentinel:
- Ghost-job tracking: `first_seen_at`, `last_seen_at`, `repost_count`, and a ghost score.
- Hybrid matching: hard blockers, then BM25 keyword scoring, then an LLM rating.
- Source taxonomy: clean API, company ATS boards, and fragile scrapers, all feeding one normalized schema.

Sources:
- Bundesagentur für Arbeit (BA) REST API.
- JobSpy (Indeed, LinkedIn).
- Greenhouse, Lever, and Personio ATS boards.

Storage is one SQLite database. Cross-portal dedup uses a fingerprint plus rapidfuzz matching.

UI is FastAPI + Jinja + HTMX: job list, job detail, and an application Kanban.

All LLM features go through a custom OpenAI-compatible endpoint. The user supplies the URL, key, and model, for example an on-prem Qwen ~35B. LLM features:
- structured extraction
- fit rating
- Anschreiben draft
- profile from CV

There are no local embedding or reranker models. The LLM does the semantic rating, and BM25 decides which jobs reach the LLM.

New high-scoring jobs are posted to a Discord webhook. The app runs as a Docker Compose service with a built-in scheduler.

## Approach

### Step 0: Save this plan into the repo
- Before any other work, write the full content of this plan file verbatim to `implementation_plan.md` in the repo root (`/Users/lkrauch/privat/bewerbung/StellenRadar/implementation_plan.md`).
- Done when: `test -s implementation_plan.md && head -1 implementation_plan.md` prints `# StellenRadar: implementation plan`.

### Step 1: Scaffold, config, DB
- **Python and dependencies.** `uv init --package`, Python `>=3.12`, src layout `src/stellenradar/`.
  - Runtime dependencies: `httpx`, `python-jobspy>=1.5`, `rapidfuzz`, `rank-bm25`, `openai>=1.40`, `pydantic>=2`, `pydantic-settings`, `pyyaml`, `typer`, `fastapi`, `uvicorn[standard]`, `jinja2`, `python-multipart`, `apscheduler>=3.10,<4`, `markdownify`, `markdown-it-py`, `pypdf`, `defusedxml`.
  - Dev dependencies: `pytest`, `respx`, `ruff`.
  - Console script: `stellenradar = "stellenradar.cli:app"`.
- **`config.py`.**
  - `Settings(BaseSettings)` reads these env vars (and `.env`):
    - `LLM_BASE_URL: str | None`
    - `LLM_API_KEY: str = "none"`
    - `LLM_MODEL: str | None`
    - `DISCORD_WEBHOOK_URL: str | None`
    - `STELLENRADAR_DATA_DIR: Path = Path("data")`
  - `AppConfig` (pydantic) is loaded from `<data_dir>/config.yaml`.
  - `Profile` (pydantic) is loaded from `<data_dir>/profile.yaml`.
  - Packaged defaults live in `src/stellenradar/defaults/config.yaml` and `src/stellenradar/defaults/profile.yaml` (template with comments). Include both in the wheel via `[tool.hatch.build]` or the default uv build backend's package data.
- **`AppConfig` keys and defaults.** Write exactly these into `defaults/config.yaml`:
  ```yaml
  schedule: {cron: "0 7,13,19 * * *", timezone: Europe/Berlin}
  sources:
    arbeitsagentur: {enabled: true, veroeffentlicht_seit_days: 14, page_size: 100, max_pages: 10}
    jobspy: {enabled: true, sites: [indeed, linkedin], results_wanted: 50, hours_old: 72, fetch_description: false, proxies: []}
    greenhouse: {enabled: true, boards: []}      # board tokens, e.g. n26
    lever: {enabled: true, companies: []}        # "acme" or "eu:acme" for api.eu.lever.co
    personio: {enabled: true, companies: []}     # subdomain of <x>.jobs.personio.de
  ghost: {gone_after_days: 7}
  matching: {min_keyword_score: 20}
  llm: {enabled: true, concurrency: 2, max_jobs_per_run: 50, timeout_s: 180, temperature: 0.2, response_format: json_schema, extra_body: {}}
  scoring: {keyword_weight: 0.3, llm_weight: 0.7}
  notify: {min_score: 75, max_per_run: 20}
  ```
  - `llm.response_format` is one of `json_schema | json_object | none`.
  - `llm.extra_body` is passed through as `extra_body` to `chat.completions.create`. Document in the YAML comment that `{chat_template_kwargs: {enable_thinking: false}}` disables Qwen3 thinking on vLLM/SGLang.
- **`Profile` model.** Write it as the template:
  ```yaml
  name: ""
  cv_path: cv.md                 # relative to data dir; plain text/markdown extracted CV
  target_titles: []              # e.g. ["Python Entwickler", "Backend Engineer"]
  seniority: [mid, senior]       # subset of student|junior|mid|senior|lead
  must_have: []                  # each item: string or list of alternatives; ALL items required, alternatives OR'd
  nice_to_have: []
  exclude_title_keywords: []
  exclude_companies: []
  block_zeitarbeit: true
  min_salary_eur: null           # yearly; blocks only when the salary is known
  remote: any                    # any | remote_only
  languages: {german: C1, english: C1}   # A1..C2 | native
  locations:                     # search area (radius applies to every source); each location x every title -> one query (sources cap titles with `max_titles`)
    - {wo: Berlin, umkreis_km: 50}
  ```
  - `must_have` items are typed `list[str | list[str]]`.
  - Validate `seniority` and the language levels with `Literal` types.
- **`db.py`.**
  - `connect(path) -> sqlite3.Connection` sets `row_factory=sqlite3.Row` and runs `PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=30000`.
  - `migrate(conn)` applies `MIGRATIONS: list[str]` (SQL scripts) at indexes `>= PRAGMA user_version`, then sets `user_version`.
  - All timestamps are ISO-8601 UTC TEXT. Migration 0 creates:
    ```sql
    CREATE TABLE jobs (
      id INTEGER PRIMARY KEY,
      fingerprint TEXT NOT NULL,
      title TEXT NOT NULL, company TEXT NOT NULL, city TEXT NOT NULL DEFAULT '',
      title_norm TEXT NOT NULL, company_norm TEXT NOT NULL, city_norm TEXT NOT NULL DEFAULT '',
      description TEXT NOT NULL DEFAULT '',
      remote INTEGER, salary_min INTEGER, salary_max INTEGER,
      first_posted_at TEXT, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
      repost_count INTEGER NOT NULL DEFAULT 0,
      status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','gone')),
      ghost_score INTEGER NOT NULL DEFAULT 0, ghost_reasons TEXT NOT NULL DEFAULT '[]',
      blocked_reasons TEXT NOT NULL DEFAULT '[]',
      keyword_score REAL, llm_score INTEGER, final_score REAL,
      hidden INTEGER NOT NULL DEFAULT 0,
      notified_at TEXT
    );
    CREATE INDEX jobs_fingerprint ON jobs(fingerprint);
    CREATE INDEX jobs_company_norm ON jobs(company_norm);
    CREATE TABLE postings (
      id INTEGER PRIMARY KEY,
      job_id INTEGER NOT NULL REFERENCES jobs(id),
      source TEXT NOT NULL, source_kind TEXT NOT NULL CHECK (source_kind IN ('api','ats','scraper')),
      source_id TEXT NOT NULL, url TEXT NOT NULL, apply_url TEXT,
      title TEXT NOT NULL, company TEXT NOT NULL, location_raw TEXT NOT NULL DEFAULT '',
      description TEXT NOT NULL DEFAULT '', posted_at TEXT,
      first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','gone')),
      raw_json TEXT NOT NULL,
      UNIQUE (source, source_id)
    );
    CREATE INDEX postings_job ON postings(job_id);
    CREATE TABLE assessments (
      job_id INTEGER NOT NULL REFERENCES jobs(id),
      profile_hash TEXT NOT NULL, prompt_version INTEGER NOT NULL, model TEXT NOT NULL,
      result_json TEXT, error TEXT, created_at TEXT NOT NULL,
      PRIMARY KEY (job_id, profile_hash, prompt_version)
    );
    CREATE TABLE applications (
      job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
      stage TEXT NOT NULL CHECK (stage IN ('interested','applied','interview','offer','rejected','withdrawn')),
      notes TEXT NOT NULL DEFAULT '', cover_letter TEXT, applied_at TEXT, updated_at TEXT NOT NULL
    );
    CREATE TABLE application_events (
      id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id),
      from_stage TEXT, to_stage TEXT NOT NULL, at TEXT NOT NULL
    );
    CREATE TABLE runs (
      id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
      status TEXT NOT NULL CHECK (status IN ('running','ok','partial','failed')),
      stats_json TEXT NOT NULL DEFAULT '{}', errors_json TEXT NOT NULL DEFAULT '{}'
    );
    ```
- **`cli.py` (typer) `init` command.**
  - Creates the data dir.
  - Copies the default `config.yaml` / `profile.yaml` only if they are missing.
  - Runs `migrate`.

### Step 2: Normalized schema, normalization, dedup, ghost tracking
- **`models.py`.**
  - `SourceKind(StrEnum)`: `api`, `ats`, `scraper`.
  - `Posting(BaseModel)` fields:
    - `source: str` (`arbeitsagentur|indeed|linkedin|greenhouse|lever|personio`)
    - `source_kind: SourceKind`
    - `source_id: str`, `url: str`, `apply_url: str | None`
    - `title: str`, `company: str`
    - `city: str = ""`, `location_raw: str = ""`
    - `remote: bool | None`
    - `description: str = ""` (always markdown)
    - `posted_at: date | None`
    - `salary_min: int | None`, `salary_max: int | None` (yearly EUR)
    - `is_agency: bool | None`
    - `raw: dict`
- **`normalize.py`.**
  - `norm_title(s)`:
    - casefold
    - remove gender tags via regex `\(\s*[mwfdxi]\s*(/\s*[mwfdxi]\s*){1,3}\)`, plus `\((all genders|alle geschlechter|gn\*?|m/w/d)\)` and `\b(m/w/d|w/m/d|m/f/d|d/f/m|f/m/d)\b`
    - strip `*in`/`:in`/`/-in` suffixes
    - replace `-|/|–|,` with space and collapse whitespace
  - `norm_company(s)`:
    - casefold; collapse whitespace (handles `"BearingPoint  GmbH"`)
    - strip trailing legal forms, repeating until stable: `gmbh & co. kg`, `gmbh & co kg`, `ug (haftungsbeschränkt)`, `gmbh`, `mbh`, `ag`, `se`, `kg`, `kgaa`, `ohg`, `gbr`, `e.v.`, `ug`, `inc.`, `inc`, `ltd.`, `ltd`, `llc`, `plc`, `b.v.`, `s.a.`
    - strip punctuation
  - `norm_city(s)`:
    - take the part before the first `,`; casefold
    - transliterate `ä→ae, ö→oe, ü→ue, ß→ss`
    - apply aliases `{munich: muenchen, cologne: koeln, nuremberg: nuernberg, hanover: hannover, dusseldorf: duesseldorf, "frankfurt am main": frankfurt, "frankfurt a.m.": frankfurt, "halle (saale)": halle}`
    - strip suffix tokens ` (saale)`, ` an der ...`, ` am main`
  - `fingerprint(company_norm, title_norm, city_norm) = sha1("|".join(...)).hexdigest()[:16]`.
  - `html_to_md(html)` = `markdownify(html.unescape(html_str), heading_style="ATX")`. Reuse JobSpy's own `markdownify` dependency; no other converter.
- **`dedup.py`: `upsert_posting(conn, p: Posting, now) -> Literal["seen","attached","repost","new"]`.**
  1. If `(source, source_id)` exists:
     - Update the posting: `last_seen_at=now`, `status='active'`, and fill in a description that was empty.
     - Update the job: `last_seen_at=now`, `status='active'`.
     - Return `seen`.
  2. Compute the norms and the fingerprint. Find the job match:
     - (a) A job with the same `fingerprint`.
     - (b) Otherwise, any job with the same `company_norm` (exact, non-empty) that passes all three checks:
       - `rapidfuzz.fuzz.token_set_ratio(title_norm, job.title_norm) >= 85`
       - `city_norm` is equal, either side is empty, or either side has `remote=1`
       - Description check: if both descriptions are `>= 200` chars, `fuzz.token_set_ratio(desc[:3000], job.description[:3000]) >= 80`; otherwise require title ratio `>= 92`.
       
       Pick the highest title ratio.
  3. Match found:
     - Insert the posting with that `job_id`.
     - It is a repost if the job had `status='gone'`, or if the job already has a posting from the same `source`. Then increment `repost_count`.
     - Set the job to `status='active'` and `last_seen_at=now`.
     - Set `first_posted_at = min(existing, p.posted_at)`.
     - Replace `job.description` if the new one is longer.
     - Fill null `salary_*` / `remote` values.
     - Return `repost` or `attached`.
     
     A cross-source duplicate (BA and Indeed) is **not** a repost.
  4. No match: insert the job and the posting. Return `new`.
- **`ghost.py`.**
  - `mark_gone(conn, now, gone_after_days)`: postings with `last_seen_at < now - gone_after_days` become `gone`. Jobs with no active postings become `gone`.
  - `ghost_eval(job) -> (score, reasons)` with `open_days = last_seen_at - min(first_seen_at, first_posted_at)`:
    - `open_days > 120` → +60 `"open_120d"`; else `> 60` → +40 `"open_60d"`
    - `repost_count >= 4` → +50 `"reposted_4x"`; else `>= 2` → +30 `"reposted_2x"`
    - title matches `talentpool|talent pool|initiativbewerbung|pool` → +30 `"talent_pool"`
    - Clamp to 0–100. A job is a ghost when `ghost_score >= 50`.
  - `update_ghosts(conn)` writes the score and reasons for all active jobs.

### Step 3: Source adapters (one module each; isolated failure)
- **`sources/base.py`.**
  - `class Source(Protocol): name: str; kind: SourceKind; def fetch(self, profile: Profile) -> Iterator[Posting]`
  - `make_http_client()` → `httpx.Client(timeout=30, headers={"User-Agent": "StellenRadar/0.1"}, transport=httpx.HTTPTransport(retries=2), follow_redirects=True)`
  - `build_sources(cfg, settings, client) -> list[Source]` returns only the enabled sources.
- **`sources/arbeitsagentur.py` (kind `api`).** All endpoints were verified live.
  - Search:
    - `GET https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v6/jobs`, header `X-API-Key: jobboerse-jobsuche`
    - Params: `was`, `wo`, `umkreis`, `angebotsart`, `veroeffentlichtseit`, `size=page_size`, `page`
    - `angebotsart`: 1 (Arbeit) always; also 4 (Ausbildung/duales Studium) and 34 (Praktikum/Trainee/Werkstudent) when `student` is in `profile.seniority`, one query each.
    - Remote query (`remote: remote_only`): no `wo`/`umkreis`, `homeoffice=prozentual_100` (fully remote, Germany-wide; probed 2026-12-15, `arbeitszeit=ho` returns 0).
    - When `block_zeitarbeit` is set, also send `zeitarbeit=false` and `pav=false`. With these params, a Munich query dropped from 205 to 138 results.
    - Page from 1. Stop when the `ergebnisliste` key is missing or empty (pages past the end omit the key), when `page*size >= maxErgebnisse`, or at `max_pages`.
  - Item mapping:
    - `referenznummer` → `source_id`
    - `stellenangebotsTitel` → `title`; `firma` → `company`
    - `stellenlokationen[0].adresse.ort` → `city`; join all `ort` values into `location_raw`
    - `homeofficicemoeglich` → `remote` (True if true, else None)
    - `datumErsteVeroeffentlichung` → `posted_at`
    - Salary: if `verguetungsangabe == "JAHRESGEHALT"`, use `gehaltsspanneVon/Bis` as is. If it is `"MONATSGEHALT"` (unverified value — confirm), multiply by 12. Otherwise leave salary null.
    - `url = f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{refnr}"`; `apply_url = item.get("externeURL")`
    - `is_agency = None`
  - Details: only for postings not already stored with a non-empty description. Check with `SELECT 1 FROM postings WHERE source='arbeitsagentur' AND source_id=? AND description != ''`; the adapter gets a `has_description(source_id)` callable injected.
    - `GET .../pc/v4/jobdetails/{base64(refnr)}` → `stellenangebotsBeschreibung` (already markdown).
    - Sequential, with `time.sleep(0.3)` between calls.
    - On HTTP error, keep an empty description and log a warning.
  - Dedup search results across multiple location x title queries by `referenznummer` inside one fetch.
- **`sources/jobspy_source.py` (kind `scraper`).** Per profile search, call `jobspy.scrape_jobs` with:
  - `site_name=cfg.sites`, `search_term=was`, `location=wo`
  - `distance=max(5, round(umkreis_km/1.609))`
  - `results_wanted`, `hours_old`, `country_indeed="Germany"`
  - `description_format="markdown"`, `fetch_description=cfg.fetch_description`, `verbose=0`
  - `proxies=cfg.proxies or None`

  Do not enable `google` or `glassdoor` by default. JobSpy's README says Google Jobs is currently unavailable. Users can still add Glassdoor in config.
  - Errors: read `df.attrs.get("errors", {})` and log each entry. Raise `SourceError` only if every site errored, so the pipeline records the run as partial.
  - Row mapping:
    - `source=row.site`, `source_id=str(row.id)`, `url=row.job_url`, `apply_url=row.job_url_direct`
    - `city=row.location.split(",")[0]`, `location_raw=row.location`
    - `remote=row.is_remote`, `posted_at=row.date_posted`, `description=row.description or ""`
    - Salary only when `currency == "EUR"`: `interval=yearly` as is, `monthly` ×12, `hourly` ×2080; other intervals give null.
    - Convert pandas NaN/NaT to None with a helper `_clean(v)`.
  - Skip rows with an empty title or company.
- **`sources/greenhouse.py` (kind `ats`).** For each board token:
  - `GET https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true`
  - Map `id`, `title`, `absolute_url`, `location.name` → `city`/`location_raw`, `first_published[:10]` → `posted_at`
  - `description = html_to_md(content)`
  - `company`: `job.get("company_name")` if present, else the token, title-cased
- **`sources/lever.py` (kind `ats`).** Entries are `acme` or `eu:acme`. `eu:` uses host `api.eu.lever.co`, otherwise `api.lever.co`.
  - `GET https://{host}/v0/postings/{company}?mode=json`
  - Map `id`, `text`, `hostedUrl`, `applyUrl`
  - `categories.location` → city; `categories.allLocations` joined → `location_raw`
  - `workplaceType == "remote"` → `remote=True`
  - `createdAt` (epoch ms) → `posted_at`
  - `description = descriptionPlain + each lists[i]: "## {text}\n" + html_to_md(content) + additionalPlain`
  - `company = company` slug, title-cased
- **`sources/personio.py` (kind `ats`).** For each subdomain:
  - `GET https://{sub}.jobs.personio.de/xml?language=de`, parsed with `defusedxml.ElementTree`.
  - Each `<position>` maps:
    - `id` → `source_id`; `name` → `title`
    - `subcompany` or sub → `company`
    - `office` → city; office + `additionalOffices/office` → `location_raw`
    - `createdAt[:10]` → `posted_at`
    - `jobDescriptions/jobDescription/{name,value}` → `"## name\n" + html_to_md(value)`
    - `url = f"https://{sub}.jobs.personio.de/job/{id}"`; `apply_url = applyUrl`
- **Search area (one location rule for every source).** `geo.py` with the bundled GeoNames DE gazetteer (`defaults/geo_de.tsv.gz`, CC BY 4.0, built by `scripts/build_geo_de.py`; keys `norm_city(name)` and PLZ).
  - `SearchArea.from_profile(profile).contains(location, remote)`: True when a resolved place lies within `umkreis_km` of a profile location (haversine) or the job is remote; False when all resolved places are outside or the location is abroad; None (unknown: unresolvable place, remote/Germany-wide words) otherwise. None never drops or blocks.
  - Sources whose site ignores location (Greenhouse, Lever, Personio, karriere_bw, stellenanzeigen) drop `contains is False` postings at fetch time (`AreaFilter`, counted in a warning). Stored jobs get the `outside_area` blocker (Step 5); description enrichment skips them.
  - A profile location missing from the gazetteer matches by exact `norm_city` and is reported as a run error under `profile`.
  - `remote: remote_only` adds one Germany-wide remote query per title: BA `homeoffice=prozentual_100`, LinkedIn `location=Germany&f_WT=2`, jobspy `is_remote=True`, Xing `remoteOption=FULL_REMOTE.050e26`.
  - Store all titles. Relevance filtering happens in matching.

### Step 4: Pipeline and CLI `run`
- **`pipeline.py`: `run_once(settings, cfg, profile, *, only_sources: set[str] | None = None, use_llm: bool = True) -> int` (run id).**
  1. Refuse to start if `runs` has a `running` row with `started_at` newer than 2 h. Raise `RunInProgress`.
  2. Insert a `running` row.
  3. For each source: `try: for p in src.fetch(profile): stats[upsert_posting(...)] += 1` inside one transaction per source. On exception, record `errors[src.name] = repr(e)` and continue.
  4. `mark_gone`, then `update_ghosts`.
  5. `matching.score.rescore(conn, profile, cv_text, cfg)` (Step 5). `cv_text` is `<data>/cv.md` read as text, or `""` if the file is missing.
  6. If `use_llm and cfg.llm.enabled and settings.LLM_BASE_URL and settings.LLM_MODEL`: `llm.assess.assess_pending(...)` (Step 6). Otherwise log `"LLM disabled: LLM_BASE_URL/LLM_MODEL not set"` once.
  7. `notify.discord.notify_new(...)` (Step 7) if `DISCORD_WEBHOOK_URL` is set.
  8. Set the run status: `ok` (no errors), `partial` (some sources errored), or `failed` (exception outside the source loop; re-raise after recording).
  9. Store `stats_json` with keys `new, attached, repost, seen, blocked, assessed, notified` and per-source counts `per_source`.
- If `profile.yaml` is missing, record a `failed` run with error `"profile.yaml missing: create it via /profile or `stellenradar profile init`"`.
- **CLI commands.**
  - `stellenradar run [--source NAME ...] [--no-llm]` prints the stats table.
  - `stellenradar rescore [--llm]` re-runs matching. With `--llm`, it also re-runs `assess_pending` for jobs whose assessment for the current hash and version is missing.

### Step 5: Matching (hard blockers → BM25 → final score)
- **`matching/blockers.py`: `pre_blockers(job, profile) -> list[str]`.** Each rule appends a reason string:
  - `"zeitarbeit"`: only if `block_zeitarbeit`. Triggers when the company contains an entry of `STAFFING_AGENCIES`, or the description matches `arbeitnehmerüberlassung|zeitarbeit\w*|personaldienstleistung\w*|personaldienstleister\w*|im auftrag unseres kunden|für unseren kunden`. The plural "für unsere Kunden" (for our customers) is NOT a signal: every service company uses it.
    - `STAFFING_AGENCIES` covers IT and general agencies (randstad, adecco, manpower, hays, gulp, dekra arbeit, trenkwalder, i.k. hofmann, zag personal, gi group, tempo-team, …); `profile.exclude_companies` extends it.
  - `"outside_area"`: the job's locations (every posting's `location_raw`, else `city`) are outside the search area (Step 3); a job with `remote = 1` never is.
  - `"not_remote"`: `remote: remote_only` and the posting says `remote = 0`.
  - `"seniority:<cls>"`: classify `title_norm` in this order:
    - `student`: `werkstudent|praktikum|praktikant|\bintern\b|internship|ausbildung|azubi|duales studium|abschlussarbeit|thesis|bachelorand|masterand`
    - `lead`: `\blead\b|principal|head of|\bleiter(in)?\b|\bleitung\b` and `-leiter`/`-leitung` compounds of managerial units only (team, abteilung, bereich, gruppe, referat, amt, fachbereich, sachgebiet, dienststelle, standort, niederlassung, geschäftsbereich, betrieb, pflegedienst, kita, schul). Projekt-/Bau-/Filialleiter and "staff" are ordinary titles in many fields: the LLM judges them.
    - `senior`: `senior|\bsr\b|erfahren`
    - `junior`: `junior|\bjr\b|einsteiger|graduate|trainee|absolvent`
    
    Rules:
    - If the match sits inside parentheses (e.g. `(senior)`), the class set is `{mid, cls}`. Otherwise it is `{cls}`.
    - No match means the title is unclassified, and the job is never blocked on seniority.
    - Block if the class set does not intersect `profile.seniority`, unless the title contains a target title with the same seniority signal (target "Teamleiter Logistik" → that lead role is wanted).
  - `"missing:<item>"`: only when `len(description) >= MIN_DESCRIPTION_CHARS` (200, the LLM candidate gate). For each `must_have` item (a string or a list of alternatives), fail if no alternative matches title + description.
    - Match with `(?<![\w])` + `re.escape(term)` + `(?![\w])`, case-insensitive. This handles `c++`, `c#`, and `.net`.
  - `"excluded_title:<kw>"`: a term from `exclude_title_keywords` occurs in `title_norm`.
  - `"excluded_company"`: `norm_company(x) == company_norm` for any x in `exclude_companies`.
  - `"salary_below_min"`: `min_salary_eur` is set and `salary_max` is known and `< min_salary_eur`.
  - Location is one rule for all sources (`outside_area` above): server-side `wo`/`umkreis` scoping is not trusted alone, and a profile location change takes effect on the next rescore.
- **`matching/bm25.py`: `keyword_scores(jobs, profile) -> dict[job_id, float]`.**
  - Tokenizer: casefold, then split on `[^\wäöüß+#.]+`, then strip trailing `.`, then drop tokens of length 1 and stopwords in a built-in DE+EN list (~150 words, constant `STOPWORDS`).
  - Document = title tokens repeated 3× + description tokens.
  - Query = tokens of `target_titles` + every `must_have`/`nice_to_have` term.
  - Use `rank_bm25.BM25Okapi` over all active, non-hidden jobs. Score = `100 * s / max(s)` (0 if max is 0).
- **`matching/score.py`.**
  - `rescore(conn, profile, cv_text, cfg)`. This is the ONLY writer of `blocked_reasons`, `keyword_score`, `llm_score`, and `final_score`. For all active jobs:
    - Load the current assessment: the `assessments` row for `(job_id, profile_hash(profile, cv_text), ASSESS_PROMPT_VERSION)` with `error IS NULL`.
    - `llm_score` = its `fit_score`, or NULL if there is none. A profile or CV change therefore un-rates jobs, and `assess_pending` re-rates them.
    - `blocked_reasons` = `pre_blockers(job, profile)` + `post_blockers(assessment, profile)` (if an assessment exists), deduplicated, as a JSON list.
    - `keyword_score` from `keyword_scores`.
    - `final_score`:
      - If `llm_score` is not null: `keyword_weight*keyword + llm_weight*llm`.
      - Otherwise: `keyword_score`. The UI marks it "unrated".
  - Blocked jobs keep their scores but are excluded from LLM work and notifications.
- **`profile_hash(profile, cv_text)`** = `sha256(json.dumps(profile.model_dump(mode="json"), sort_keys=True) + cv_text).hexdigest()[:12]`. Put it in `matching/score.py`.
- **`matching/blockers.py: post_blockers(a: Assessment, profile) -> list[str]`:**
  - `a.is_staffing_agency and profile.block_zeitarbeit` → `"zeitarbeit"`
  - `a.seniority` not `unknown` and not in `profile.seniority` → `f"seniority:{a.seniority}"`
  - `german_level_required` above `profile.languages.german` → `"german_level"`; same for English → `"english_level"`
    - Order: `none<A1<A2<B1<B2<C1<C2<native`. `unknown` never blocks.
  - `profile.remote == "remote_only" and a.remote == "onsite"` → `"not_remote"`
  - `min_salary_eur` set and `a.salary_max_eur` known and below it → `"salary_below_min"`

### Step 6: LLM features (custom OpenAI-compatible endpoint)
- **`llm/client.py`.**
  - `LLMClient` wraps `openai.OpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY, timeout=cfg.llm.timeout_s, max_retries=2)`.
  - `chat_json(messages, schema_model: type[BaseModel]) -> BaseModel`:
    - Sends `response_format` per config:
      - `json_schema` → `{"type":"json_schema","json_schema":{"name":schema_model.__name__,"schema":schema_model.model_json_schema()}}` (no `strict` key; on-prem servers like vLLM enforce the schema through guided decoding). Schema models use `model_config = ConfigDict(extra="forbid")`.
      - `json_object` → `{"type":"json_object"}`
      - `none` → omitted
    - Sends `temperature` and `extra_body=cfg.llm.extra_body`.
    - Post-processing:
      - Strip `<think>…</think>` (regex DOTALL).
      - Take the substring from the first `{` to the last `}`.
      - Validate with `model_validate_json`.
    - On `ValidationError` or `JSONDecodeError`, retry once with an extra user message `"Your previous answer was invalid: {err}. Reply with JSON only matching the schema."`. If the retry also fails, raise `LLMOutputError`.
  - `chat_text(messages) -> str` strips think blocks too.
- **`llm/prompts.py`.**
  - `ASSESS_PROMPT_VERSION = 1`.
  - Prompt builders hold the system prompts. Truncation: job description to 12 000 chars, CV to 8 000 chars.
- **Assess (extraction + fit in ONE call per job).**
  - `llm/assess.py: Assessment(BaseModel)`:
    - `seniority: Literal["student","junior","mid","senior","lead","unknown"]`
    - `remote: Literal["onsite","hybrid","remote","unknown"]`, `remote_days_per_week: int | None`
    - `salary_min_eur: int | None`, `salary_max_eur: int | None`
    - `key_requirements: list[str]` (skills, qualifications, certificates or tools; `ASSESS_PROMPT_VERSION = 2` also gives the prompt the job location and remote flag)
    - `german_level_required` and `english_level_required`: `Literal["none","A1","A2","B1","B2","C1","C2","native","unknown"]`
    - `is_staffing_agency: bool`
    - `contract: Literal["permanent","fixed_term","freelance","unknown"]`
    - `fit_score: int = Field(ge=0, le=100)`
    - `fit_reasons: list[str]` (≤5), `gaps: list[str]` (≤5)
    - `summary: str` (≤300 chars, English)
  - The system prompt gives a rubric:
    - 90+ = nearly all requirements met at the right level.
    - 70–89 = strong with minor gaps.
    - 40–69 = partial.
    - <40 = poor.
    - The model must base the score on evidence in the posting versus the CV and profile.
  - `assess_pending(conn, client, profile, cv_text, cfg)`:
    - Candidates: active, not hidden, `blocked_reasons == '[]'`, `keyword_score >= matching.min_keyword_score`, and no `assessments` row for `(job_id, profile_hash, ASSESS_PROMPT_VERSION)` with `error IS NULL`.
    - Order by `keyword_score DESC`, limit `llm.max_jobs_per_run`.
    - Run with `ThreadPoolExecutor(cfg.llm.concurrency)`. DB writes happen on the main thread as futures complete.
    - Upsert the row into `assessments`: `result_json`, or `error` on `LLMOutputError` or `openai.APIError`.
    - On success, fill null `jobs.salary_min/salary_max` from `salary_min_eur/salary_max_eur`. Fill null `jobs.remote`: 1 for `remote`, 0 for `onsite`; leave it unchanged for `hybrid`/`unknown`.
    - After all futures finish, call `rescore(conn, profile, cv_text, cfg)`. That sets `llm_score`, the post-LLM blockers, and `final_score`.
  - `assess_one(conn, client, job_id, profile, cv_text, cfg)` does the same for a single job, ignoring the candidate filters. The UI "re-assess" button uses it.
- **Cover letter: `llm/cover_letter.py: generate(job, assessment, profile, cv_text) -> str`.**
  - Uses `chat_text`.
  - Prompt: write an Anschreiben in the posting's language. No address block. ≤350 words. Concrete matches from CV to requirements. No invented facts.
  - Persist in `applications.cover_letter`. Create the application with `stage='interested'` if it is missing, and add an `application_events` row.
- **Profile from CV: `llm/profile_from_cv.py`.**
  - `extract_cv_text(path)`: `.pdf` → `pypdf.PdfReader` pages joined; `.md/.txt` → read. Other extensions raise `ValueError("unsupported CV format")`.
  - `draft_profile(client, cv_text, search_wo=None, search_umkreis_km=None) -> Profile` calls `chat_json` with a `ProfileDraft` schema (same fields as `Profile` minus `cv_path`, `name` and `locations`). `locations` come only from the explicit `--wo`/`--umkreis-km` options, since a CV carries no location. Merge the draft onto the template defaults.
  - CLI `stellenradar profile init --cv PATH [--force]`:
    - Writes `<data>/cv.md` (extracted text) and `<data>/profile.yaml`, dumped with `yaml.safe_dump(sort_keys=False, allow_unicode=True)`.
    - Refuses to overwrite an existing `profile.yaml` without `--force`.
- **CLI `stellenradar test-llm`.** Sends one `chat_json` call with a trivial schema `{ok: bool, model: str}`, then prints the result and the latency. Exits 1 on failure with the error. This lets the user check their endpoint and the `response_format` setting.

### Step 7: Discord notifications
- **`notify/discord.py: notify_new(conn, webhook_url, cfg)`.**
  - Selects jobs that are active, not hidden, unblocked, `llm_score IS NOT NULL`, `notified_at IS NULL`, and `final_score >= notify.min_score`. Order by `final_score DESC`, limit `notify.max_per_run`.
  - POSTs `{"username":"StellenRadar","embeds":[...]}` in chunks of 10 embeds. Each embed:
    - `title = f"{final:.0f} · {title}"[:256]`
    - `url` = the job's first posting url
    - `description = f"**{company}** · {city}\n{summary}"[:4096]`
    - `color`: `0x2ecc71` if ≥85, else `0xf1c40f`
    - `footer.text`: sources joined with `, `, plus ` · ⚠ ghost` when `ghost_score >= 50`
  - On HTTP 429, sleep `retry_after` from the JSON body (seconds, float) and retry once.
  - Set `notified_at` only for jobs in chunks that got a 2xx. Failures are logged and counted, not raised.
- **CLI `stellenradar notify-test`** posts one test embed.

### Step 8: Web UI (FastAPI + Jinja2 + HTMX) and scheduler
- **Static files.** Vendor `htmx.min.js` (2.x) and `pico.min.css` (v2) into `src/stellenradar/web/static/`, downloaded once while implementing. No CDN. One small `app.css` covers score and ghost badges and the Kanban grid.
- **`web/app.py`: `create_app() -> FastAPI` with a lifespan that:**
  1. Runs `init` logic: create missing defaults and run `migrate`.
  2. Starts an APScheduler `BackgroundScheduler(timezone=cfg.schedule.timezone)` with job `run_once` and `CronTrigger.from_crontab(cfg.schedule.cron)`, `max_instances=1`, `coalesce=True`.
  3. Shuts the scheduler down on exit.
- **Connections.** One sqlite connection per request via a dependency (`check_same_thread=False` not needed).
- **Markdown.** Render with `MarkdownIt("commonmark", {"html": False})` so posting HTML is never injected.
- **Routes.** Full pages extend `base.html` (nav: Jobs, Board, Runs, Profile). `partials/*` are HTMX fragments.
  - `GET /`: job list page.
    - Filter form fields: `q`, `min_score`, `source`, `show_blocked`, `show_ghost` (default true), `show_hidden`, `status=active`, `sort=score|newest`.
    - The form uses `hx-get="/jobs" hx-target="#job-table" hx-trigger="change, keyup changed delay:300ms from:input[name=q]" hx-push-url="true"`.
    - `GET /jobs` returns `partials/job_table.html`. Columns:
      - score badge (with an "unrated" style when `llm_score` is null)
      - title (link)
      - company
      - city
      - source chips
      - open days
      - `↻ N` when `repost_count > 0`
      - ghost badge with a tooltip listing the reasons
      - application stage
    - Page size is 50 with a `page` param.
    - `q` filters on `title || ' ' || company LIKE ?`.
  - `GET /jobs/{id}`: detail page. Shows:
    - header facts: first/last seen, first posted, reposts, ghost reasons, blocked reasons
    - every posting with its source link and apply link
    - the assessment: extracted fields, fit reasons, gaps
    - the rendered description
    - the application panel

    Actions (all `hx-post`, each returning the updated partial):
    - `/jobs/{id}/stage` (form `stage`): upsert `applications`; add an `application_events` row; set `applied_at` when the stage becomes `applied`.
    - `/jobs/{id}/hide` toggles `hidden`.
    - `/jobs/{id}/assess` re-runs the assessment for this job synchronously.
    - `/jobs/{id}/notes` saves notes.
    - `/jobs/{id}/cover-letter` runs `generate` synchronously with `hx-indicator` and returns a textarea partial. `/jobs/{id}/cover-letter/save` saves edits.
    - If the LLM is not configured, the LLM actions return a partial with the text `"LLM not configured (set LLM_BASE_URL, LLM_MODEL)"`.
  - `GET /board`: Kanban.
    - One column per stage in this order: interested, applied, interview, offer, rejected, withdrawn.
    - Each card has title, company, score, and a `<select name=stage>` with `hx-post="/jobs/{id}/stage" hx-target="#board" hx-select="#board"`. No drag-and-drop JS.
  - `GET /runs`: the last 50 runs with status, duration, stats, and per-source errors.
  - `POST /runs`: starts `run_once` in a background thread (`threading.Thread(daemon=True)`) and returns a "started" partial. On `RunInProgress`, it returns "already running".
  - `GET /profile`: textarea with the current `profile.yaml` text and a CV upload form.
    - `POST /profile` validates with `yaml.safe_load` → `Profile.model_validate`. On error, re-render with the message. On success, write the file.
    - `POST /profile/cv` (multipart): save the upload to `<data>/cv.<ext>`, write `<data>/cv.md`, call `draft_profile`, and return the textarea filled with the draft YAML. It is not saved until the user submits.
- **CLI `stellenradar serve [--host 127.0.0.1] [--port 8000]`** → `uvicorn.run(create_app(), ...)`.

### Step 9: Docker Compose
- **`Dockerfile`.**
  - `FROM python:3.12-slim`; `COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv`.
  - Copy `pyproject.toml` and `uv.lock`, run `uv sync --frozen --no-dev --no-install-project`, then copy `src/` and run `uv sync --frozen --no-dev`.
  - `ENV STELLENRADAR_DATA_DIR=/data PATH=/app/.venv/bin:$PATH`; `EXPOSE 8000`.
  - `CMD ["stellenradar","serve","--host","0.0.0.0","--port","8000"]`.
- **`docker-compose.yml`.** One service `stellenradar` with:
  - `build: .`, `env_file: .env`, `environment: TZ=Europe/Berlin`
  - `volumes: ["./data:/data"]`, `ports: ["127.0.0.1:8000:8000"]` (no auth, so bind only locally)
  - `extra_hosts: ["host.docker.internal:host-gateway"]` (for an LLM running on the Docker host)
  - `restart: unless-stopped`
  
  Use one process so SQLite has a single writer; the scheduler runs inside it.
- **`.env.example`.**
  - `LLM_BASE_URL=http://host.docker.internal:8001/v1`
  - `LLM_API_KEY=changeme`
  - `LLM_MODEL=qwen3-35b`
  - `DISCORD_WEBHOOK_URL=`
- **`.gitignore`**: `data/`, `.env`, `.venv/`.
- **One-off CLI in the container**: `docker compose exec stellenradar stellenradar run`.

## Critical files & anchors
- `src/stellenradar/dedup.py` `upsert_posting`: the repost vs. cross-source duplicate rule. The ghost signals depend on it.
- `src/stellenradar/sources/arbeitsagentur.py`: v6 search field names (`referenznummer`, `stellenangebotsTitel`, `firma`, `stellenlokationen`, `gehaltsspanneVon/Bis`, `externeURL`) differ from the older v4 docs (`refnr`, `titel`, `arbeitgeber`, `arbeitsort`). Use the v6 names.
- `src/stellenradar/llm/client.py` `chat_json`: on-prem compatibility (think stripping, the `response_format` modes, `extra_body`).
- `src/stellenradar/matching/score.py` `rescore`: the only writer of `blocked_reasons` / `final_score`. Every other path calls it, never writes those columns directly.

## Verification
Working directory is the repo root. Run `uv sync` first.

1. **Unit tests (`uv run pytest -q`).**
   - Fixtures in `tests/fixtures/`, captured once with curl:
     - `ba_search.json`: v6 `was=Softwareentwickler&wo=München&size=5`
     - `ba_detail.json`
     - `greenhouse_n26.json`
     - `lever_leverdemo.json`
     - `personio_personio.xml`
   - HTTP is mocked with `respx`. Required cases:
     - `test_normalize.py`: `"(Senior) Python Entwickler (m/w/d)"` → `"(senior) python entwickler"`. `norm_company("BearingPoint  GmbH") == "bearingpoint"`. `norm_city("Frankfurt am Main") == norm_city("Frankfurt, Hessen") == "frankfurt"`. `norm_city("Munich") == "muenchen"`.
     - `test_dedup.py`:
       - Same posting twice → `new` then `seen`.
       - BA + Indeed posting with the same company/title/city → `attached`, `repost_count == 0`.
       - Indeed posting with a new `source_id` but the same fingerprint → `repost`, `repost_count == 1`.
       - Job marked gone, then a new posting → `repost` and status `active`.
       - Same company with title ratio < 85 → `new`.
     - `test_ghost.py`: `first_seen` 130 days ago with `repost_count` 2 → score 90 with reasons `["open_120d","reposted_2x"]`.
     - `test_blockers.py`:
       - `"Werkstudent Python"` with profile `[mid, senior]` → `seniority:student`.
       - `"(Senior) Backend Engineer"` with `[mid]` → not blocked.
       - must_have `[["aws","gcp"]]` with a 400-char description mentioning only Azure → `missing:aws|gcp`.
       - Company `"Randstad Deutschland GmbH & Co. KG"` → `zeitarbeit`.
       - `c++` in the description satisfies `must_have: ["c++"]`.
     - `test_sources.py`: each adapter maps its fixture into `Posting`s with non-empty title, company, url, and source_id. The BA adapter stops paging when `ergebnisliste` is missing. The Greenhouse adapter drops the `Madrid` posting.
     - `test_llm_client.py` (respx on `/v1/chat/completions`):
       - A reply `"<think>x</think>{...valid...}"` parses.
       - An invalid first reply followed by a valid second reply parses after exactly 2 requests.
       - Two invalid replies raise `LLMOutputError`.
     - `test_discord.py`: 12 qualifying jobs → 2 POSTs (10 + 2 embeds). A 500 on the second chunk leaves those 2 jobs with `notified_at IS NULL`.
2. **Live ingest without the LLM.**
   - Setup: `uv run stellenradar init`, then edit `data/profile.yaml`: `locations: [{wo: Berlin, umkreis_km: 30}]`, `target_titles: ["Python Entwickler","Backend Developer"]`.
   - Run `uv run stellenradar run --no-llm`. Expected: stats show `new > 0` for `arbeitsagentur` and `indeed`. `sqlite3 data/stellenradar.db "select count(*) from jobs where keyword_score is not null"` > 0.
   - Run it a second time: `new` is ≈0 and `seen` > 0.
   - `select count(*) from jobs j where (select count(distinct source) from postings p where p.job_id=j.id) > 1` returns ≥0 rows without error. Inspect a sample to confirm cross-source merges.
3. **LLM.**
   - With `.env` filled, `uv run stellenradar test-llm` prints `ok=True`.
   - `uv run stellenradar rescore --llm`: `select count(*) from assessments where error is null` > 0, and those jobs have non-null `llm_score` and `final_score`.
   - `uv run stellenradar profile init --cv <cv.pdf> --force` writes a valid `data/profile.yaml`; reloading it with `Profile.model_validate` succeeds.
4. **UI.**
   - `uv run stellenradar serve`, then open `http://127.0.0.1:8000`.
   - Filtering by `q` updates the table without a full reload.
   - The detail page shows postings, the ghost badge, and the assessment.
   - "Anschreiben generieren" fills the textarea.
   - Changing the stage moves the card on `/board`.
   - "Run now" on `/runs` adds a run row.
5. **Discord**: `uv run stellenradar notify-test` posts an embed in the channel.
6. **Docker.**
   - `cp .env.example .env`, fill it in, `docker compose up -d --build`.
   - `curl -s 127.0.0.1:8000/ | grep -q StellenRadar`.
   - `docker compose exec stellenradar stellenradar run --no-llm` succeeds.
   - `data/stellenradar.db` exists on the host.

## Assumptions & contingencies
- **No local embedding/reranker models** (user choice). Semantic rating is the LLM `fit_score`, and BM25 gates which jobs reach the LLM (`max_jobs_per_run`). If the on-prem model is fast enough, the user raises `llm.max_jobs_per_run`; no code change.
- **Endpoint without `json_schema` support.** If `test-llm` fails with `response_format: json_schema` (an HTTP 400 mentioning response_format), the user sets `llm.response_format: json_object` or `none`. The parsing and retry path already handles free-form JSON.
- **Qwen thinking models.** Think output is stripped. To save latency, set `llm.thinking_level: off` (sent as `chat_template_kwargs: {enable_thinking: false}`).
- **`pav=false` / `zeitarbeit=false` on v6.** Both were verified to reduce results. If BA starts rejecting either param (HTTP 400), drop that param. The `zeitarbeit` blocker still filters agencies afterwards.
- **LinkedIn without `fetch_description`.** Descriptions are empty, so the `must_have` blocker skips them (the 300-char rule) and the LLM rates them on the title only. Set `jobspy.fetch_description: true` (slower, more 429s) if LinkedIn jobs get rated poorly.
- **Discord, Docker, HTMX** are the user's choices. The UI has no auth and is bound to `127.0.0.1`. For remote access, use a reverse proxy with auth, outside this scope.