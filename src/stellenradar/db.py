"""SQLite connection handling and migrations."""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS: list[str] = [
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


def migrate(conn: sqlite3.Connection) -> None:
    """Apply all migrations at index >= PRAGMA user_version."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for idx, script in enumerate(MIGRATIONS):
        if idx < version:
            continue
        conn.executescript(script)
        conn.execute(f"PRAGMA user_version={idx + 1}")
    conn.commit()