"""SQLite connection handling and migrations."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path


def _renormalize_cities(conn: sqlite3.Connection) -> None:
    """Recompute city_norm and fingerprint after a norm_city change.

    Jobs that now share a fingerprint stay separate rows.
    """
    from .normalize import fingerprint, norm_city

    rows = conn.execute("SELECT id, city, title_norm, company_norm FROM jobs").fetchall()
    for job_id, city, title_norm, company_norm in rows:
        cn = norm_city(city) if city else ""
        conn.execute(
            "UPDATE jobs SET city_norm = ?, fingerprint = ? WHERE id = ?",
            (cn, fingerprint(company_norm, title_norm, cn), job_id),
        )


MIGRATIONS: list[str | Callable[[sqlite3.Connection], None]] = [
    # 0: initial schema
    """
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
    """,
    # 1: per-posting description retry counter; purge title-only LLM assessments
    """
    ALTER TABLE postings ADD COLUMN desc_attempts INTEGER NOT NULL DEFAULT 0;
    DELETE FROM assessments WHERE job_id IN (SELECT id FROM jobs WHERE length(description) < 200);
    """,
    # 2: at most one running run; orphaned runs are failed
    """
    UPDATE runs SET status = 'failed', finished_at = COALESCE(finished_at, started_at),
      errors_json = '{"fatal": "orphaned run: process exited before finishing"}'
      WHERE status = 'running' AND id NOT IN (SELECT MAX(id) FROM runs WHERE status = 'running');
    CREATE UNIQUE INDEX runs_single_running ON runs(status) WHERE status = 'running';
    """,
    # 3: assessment retry budget
    """
    ALTER TABLE assessments ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;
    UPDATE assessments SET attempts = 1 WHERE error IS NOT NULL;
    """,
    # 4: norm_city changed; recompute city_norm and fingerprint
    _renormalize_cities,
    # 5: norm_city region words (Oldb, Westf., …) and aliases (Coblenz, Brunswick) changed
    _renormalize_cities,
    # 6: kununu employer lookups (per company_norm) and LLM salary estimates (per job)
    """
    CREATE TABLE kununu_companies (
      company_norm TEXT PRIMARY KEY,
      query TEXT NOT NULL,
      slug TEXT, country TEXT, name TEXT,
      score REAL, reviews INTEGER,
      salary_ranges_json TEXT NOT NULL DEFAULT '[]',
      fetched_at TEXT NOT NULL
    );
    CREATE TABLE salary_estimates (
      job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
      estimate_eur INTEGER, low_eur INTEGER, high_eur INTEGER,
      kununu_role TEXT, rationale TEXT NOT NULL DEFAULT '',
      model TEXT NOT NULL, prompt_version INTEGER NOT NULL,
      kununu_fetched_at TEXT NOT NULL,
      error TEXT, created_at TEXT NOT NULL
    );
    """,
    # 7: per-query coverage for confirmed-absence gone detection
    """
    ALTER TABLE postings ADD COLUMN missed_runs INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE posting_queries (
      posting_id INTEGER NOT NULL REFERENCES postings(id),
      query_key TEXT NOT NULL,
      PRIMARY KEY (posting_id, query_key)
    ) WITHOUT ROWID;
    """,
]


def connect(path: Path | str) -> sqlite3.Connection:
    """Open (creating if needed) and configure the StellenRadar database."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _statements(script: str) -> list[str]:
    """Split a SQL script into complete statements (executescript would COMMIT)."""
    out: list[str] = []
    buf = ""
    for part in script.split(";"):
        buf = f"{buf};{part}" if buf else part
        if sqlite3.complete_statement(buf + ";"):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def migrate(conn: sqlite3.Connection) -> None:
    """Apply all migrations at index >= PRAGMA user_version, one transaction each."""
    if conn.execute("PRAGMA user_version").fetchone()[0] >= len(MIGRATIONS):
        return  # fast path: get_conn calls this on every web request
    try:
        while True:
            conn.execute("BEGIN IMMEDIATE")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= len(MIGRATIONS):
                conn.rollback()
                return
            step = MIGRATIONS[version]
            if callable(step):
                step(conn)
            else:
                for stmt in _statements(step):
                    conn.execute(stmt)
            conn.execute(f"PRAGMA user_version={version + 1}")
            conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
