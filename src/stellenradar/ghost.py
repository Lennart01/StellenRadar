"""Ghost-job scoring."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta

from .util import parse_iso

_POOL_TITLE = re.compile(
    r"talent\s*-?\s*pool|talentpool|initiativbewerbung|(bewerber|kandidaten)\s*-?\s*pool",
    re.IGNORECASE,
)


def mark_gone(conn: sqlite3.Connection, now: str, gone_after_days: int, scraper_gone_after_days: int) -> None:
    """Postings not seen for their kind's window become gone; jobs without active postings too.

    Scraper postings (LinkedIn/Indeed) use a longer window: portals re-list
    jobs slowly, so absence means less there than for API/ATS sources.
    """
    cutoff_api = (_parse(now) - timedelta(days=gone_after_days)).isoformat(timespec="seconds")
    cutoff_scraper = (_parse(now) - timedelta(days=scraper_gone_after_days)).isoformat(timespec="seconds")
    conn.execute(
        """UPDATE postings SET status = 'gone' WHERE status = 'active' AND last_seen_at <
           CASE source_kind WHEN 'scraper' THEN :cutoff_scraper ELSE :cutoff_api END""",
        {"cutoff_api": cutoff_api, "cutoff_scraper": cutoff_scraper},
    )
    conn.execute(
        """UPDATE jobs SET status = 'gone'
           WHERE status = 'active'
             AND NOT EXISTS (SELECT 1 FROM postings WHERE postings.job_id = jobs.id AND postings.status = 'active')"""
    )


def recount_reposts(conn: sqlite3.Connection) -> None:
    """Recompute repost_count for every job; idempotent and order-independent.

    A posting counts as a repost only when an earlier posting of the same job
    stopped being seen (gone) or belongs to another source before it first
    appeared. Two live rows of the same source in one run (multi-opening) do
    not count.
    """
    conn.execute(
        """UPDATE jobs SET repost_count = (
          SELECT COUNT(*) FROM postings q WHERE q.job_id = jobs.id AND EXISTS (
            SELECT 1 FROM postings p
            WHERE p.job_id = q.job_id AND p.id <> q.id AND p.last_seen_at < q.first_seen_at
              AND (p.source = q.source OR p.status = 'gone')))"""
    )


def ghost_eval(job: sqlite3.Row | dict) -> tuple[int, list[str]]:
    """Score ghost signals. A job is a ghost when score >= 50."""
    if isinstance(job, sqlite3.Row):
        first_seen = job["first_seen_at"]
        first_posted = job["first_posted_at"]
        last_seen = job["last_seen_at"]
        repost_count = job["repost_count"]
        title = job["title"]
    else:
        first_seen = job.get("first_seen_at")
        first_posted = job.get("first_posted_at")
        last_seen = job.get("last_seen_at")
        repost_count = job.get("repost_count", 0)
        title = job.get("title", "")

    start_candidates = [ts for ts in (first_seen, first_posted) if ts]
    if not start_candidates:
        return 0, []
    start = min(start_candidates)
    open_days = (_parse(last_seen) - _parse(start)).days

    score = 0
    reasons: list[str] = []
    if open_days > 120:
        score += 60
        reasons.append("open_120d")
    elif open_days > 60:
        score += 40
        reasons.append("open_60d")
    if repost_count >= 4:
        score += 50
        reasons.append("reposted_4x")
    elif repost_count >= 2:
        score += 30
        reasons.append("reposted_2x")
    if _POOL_TITLE.search(title):
        score += 30
        reasons.append("talent_pool")
    return max(0, min(100, score)), reasons


def update_ghosts(conn: sqlite3.Connection) -> None:
    """Write ghost_score/ghost_reasons for all active jobs."""
    rows = conn.execute("SELECT * FROM jobs WHERE status = 'active'").fetchall()
    for job in rows:
        score, reasons = ghost_eval(job)
        conn.execute(
            "UPDATE jobs SET ghost_score = ?, ghost_reasons = ? WHERE id = ?",
            (score, json.dumps(reasons), job["id"]),
        )


def _parse(ts: str | None) -> datetime:
    dt = parse_iso(ts)
    if dt is None:
        return datetime.now(UTC)
    return dt