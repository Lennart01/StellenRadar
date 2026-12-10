"""Ghost-job scoring."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta

from .normalize import parse_date
from .util import parse_iso

_POOL_TITLE = re.compile(
    r"talent\s*-?\s*pool|talentpool|initiativbewerbung|(bewerber|kandidaten)\s*-?\s*pool",
    re.IGNORECASE,
)


def mark_gone(
    conn: sqlite3.Connection,
    now: str,
    gone_after_days: int,
    scraper_gone_after_days: int,
    healthy_sources: set[str],
) -> None:
    """Postings not seen for their kind's window become gone; jobs without active postings too.

    Only postings of `healthy_sources` (sources that crawled without error in
    this run) are eligible: absence after a failed or partial crawl is not
    evidence that the posting is gone. Scraper postings (LinkedIn/Indeed) use
    a longer window: portals re-list jobs slowly, so absence means less there
    than for API/ATS sources.
    """
    cutoff_api = (_parse(now) - timedelta(days=gone_after_days)).isoformat(timespec="seconds")
    cutoff_scraper = (_parse(now) - timedelta(days=scraper_gone_after_days)).isoformat(timespec="seconds")
    if healthy_sources:
        sources = sorted(healthy_sources)
        placeholders = ", ".join("?" * len(sources))
        conn.execute(
            f"""UPDATE postings SET status = 'gone' WHERE status = 'active' AND last_seen_at <
                CASE source_kind WHEN 'scraper' THEN ? ELSE ? END
                AND source IN ({placeholders})""",
            (cutoff_scraper, cutoff_api, *sources),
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
    not count. Scraper postings never serve as evidence: LinkedIn/Indeed only
    search a recent window, so a posting dropping out of it is not a takedown.
    """
    conn.execute(
        """UPDATE jobs SET repost_count = (
          SELECT COUNT(*) FROM postings q WHERE q.job_id = jobs.id AND EXISTS (
            SELECT 1 FROM postings p
            WHERE p.job_id = q.job_id AND p.id <> q.id AND p.last_seen_at < q.first_seen_at
              AND p.source_kind <> 'scraper'
              AND (p.source = q.source OR p.status = 'gone')))"""
    )


def ghost_eval(job: sqlite3.Row | dict, ba_raw: dict | None = None) -> tuple[int, list[str]]:
    """Score ghost signals. A job is a ghost when score >= 50.

    Age alone never reaches 50: a long-open posting needs a second signal
    (repeated reposts, talent-pool title, or Arbeitsagentur republish/start
    date evidence from `ba_raw`).
    """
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
    start_dt = _parse(start)
    last_dt = _parse(last_seen)
    if last_dt < start_dt:  # clock skew / bad timestamps must not yield negative ages
        return 0, []
    open_days = (last_dt - start_dt).days
    today = last_dt.date()

    ba = ba_raw or {}
    start_date = _ba_date(ba, "eintrittszeitraum", "von")
    first_published = _ba_date(ba, "datumErsteVeroeffentlichung")
    republished_from = _ba_date(ba, "veroeffentlichungszeitraum", "von")

    score = 0
    reasons: list[str] = []
    # A start date still ahead means the ad is early on purpose (Volontariat,
    # Ausbildung), so its age says nothing.
    start_ahead = start_date is not None and start_date > today
    if not start_ahead:
        if open_days > 120:
            score += 40
            reasons.append("open_120d")
        elif open_days > 60:
            score += 25
            reasons.append("open_60d")
    if repost_count >= 4:
        score += 50
        reasons.append("reposted_4x")
    elif repost_count >= 2:
        score += 30
        reasons.append("reposted_2x")
    if _POOL_TITLE.search(title):
        score += 50
        reasons.append("talent_pool")
    if (
        first_published is not None
        and republished_from is not None
        and republished_from > first_published
        and (today - first_published).days > 30
    ):
        score += 20
        reasons.append("republished")
    if start_date is not None and (today - start_date).days > 60:
        score += 25
        reasons.append("start_passed")
    return max(0, min(100, score)), reasons


def update_ghosts(conn: sqlite3.Connection) -> None:
    """Write ghost_score/ghost_reasons for all active jobs."""
    rows = conn.execute("SELECT * FROM jobs WHERE status = 'active'").fetchall()
    for job in rows:
        score, reasons = ghost_eval(job, _latest_ba_raw(conn, job["id"]))
        conn.execute(
            "UPDATE jobs SET ghost_score = ?, ghost_reasons = ? WHERE id = ?",
            (score, json.dumps(reasons), job["id"]),
        )


def _latest_ba_raw(conn: sqlite3.Connection, job_id: int) -> dict | None:
    row = conn.execute(
        """SELECT raw_json FROM postings WHERE job_id = ? AND source = 'arbeitsagentur'
           ORDER BY last_seen_at DESC LIMIT 1""",
        (job_id,),
    ).fetchone()
    if row is None or not row["raw_json"]:
        return None
    try:
        data = json.loads(row["raw_json"])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _ba_date(raw: dict, *path: str):
    """Date at `path` in the BA raw dict; None when absent or unparseable."""
    value: object = raw
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return parse_date(value) if isinstance(value, str) else None


def _parse(ts: str | None) -> datetime:
    dt = parse_iso(ts)
    if dt is None:
        return datetime.now(UTC)
    return dt
