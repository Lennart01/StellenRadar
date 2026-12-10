"""Posting upsert: dedup across portals, repost detection."""

from __future__ import annotations

import json
import sqlite3
from typing import Literal

from rapidfuzz import fuzz

from .models import MIN_DESCRIPTION_CHARS, Posting
from .normalize import fingerprint, norm_city, norm_company, norm_title

UpsertResult = Literal["seen", "attached", "repost", "new"]


def apply_description(conn: sqlite3.Connection, posting_id: int, text: str) -> None:
    """Store a description on the posting and propagate it to the job when longer.

    When the job's description is replaced, its assessments are deleted: an
    assessment (or failed attempt) of the old text must not outlive the new one.
    """
    conn.execute("UPDATE postings SET description = ? WHERE id = ?", (text, posting_id))
    row = conn.execute(
        "SELECT p.job_id, j.description AS old_desc FROM postings p JOIN jobs j ON j.id = p.job_id WHERE p.id = ?",
        (posting_id,),
    ).fetchone()
    if row is None:
        return
    job_id, old_desc = row["job_id"], row["old_desc"] or ""
    if len(text) > len(old_desc):
        conn.execute("UPDATE jobs SET description = ? WHERE id = ?", (text, job_id))
        # every stored assessment (including failed ones) is stale
        conn.execute("DELETE FROM assessments WHERE job_id = ?", (job_id,))


def _find_job_match(conn: sqlite3.Connection, p: Posting, cn: dict[str, str]) -> tuple[sqlite3.Row | None, int]:
    """Return (job_row, title_ratio). Job match per plan step 2.2."""
    fp = fingerprint(cn["company"], cn["title"], cn["city"])
    row = conn.execute("SELECT * FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()
    if row is not None:
        return row, 100

    if not cn["company"]:
        return None, 0
    candidates = conn.execute("SELECT * FROM jobs WHERE company_norm = ?", (cn["company"],)).fetchall()
    best: sqlite3.Row | None = None
    best_ratio = 0.0
    for job in candidates:
        ratio = fuzz.token_sort_ratio(cn["title"], job["title_norm"])
        if ratio < 85:
            continue
        job_city = job["city_norm"]
        if not (job_city == cn["city"] or not job_city or not cn["city"] or job["remote"] == 1):
            continue
        job_desc = job["description"] or ""
        if len(p.description) >= MIN_DESCRIPTION_CHARS and len(job_desc) >= MIN_DESCRIPTION_CHARS:
            desc_ratio = fuzz.token_set_ratio(p.description[:3000], job_desc[:3000])
            if desc_ratio < 80:
                continue
        elif ratio < 92:
            continue
        if ratio > best_ratio:
            best, best_ratio = job, ratio
    return best, int(best_ratio)


def upsert_posting(conn: sqlite3.Connection, p: Posting, now: str) -> UpsertResult:
    """Insert or refresh a posting; returns one of seen/attached/repost/new."""
    existing = conn.execute(
        "SELECT * FROM postings WHERE source = ? AND source_id = ?", (p.source, p.source_id)
    ).fetchone()
    if existing is not None:
        raw_json = json.dumps(p.raw, ensure_ascii=False, default=str) if p.raw else None
        posted_iso_seen = p.posted_at.isoformat() if p.posted_at else None
        conn.execute(
            """UPDATE postings SET last_seen_at = ?, status = 'active',
               raw_json = COALESCE(?, raw_json), posted_at = COALESCE(?, posted_at) WHERE id = ?""",
            (now, raw_json, posted_iso_seen, existing["id"]),
        )
        if not existing["description"] and p.description:
            apply_description(conn, existing["id"], p.description)
        conn.execute(
            "UPDATE jobs SET last_seen_at = ?, status = 'active' WHERE id = ?",
            (now, existing["job_id"]),
        )
        return "seen"

    cn = {
        "title": norm_title(p.title),
        "company": norm_company(p.company),
        "city": norm_city(p.city) if p.city else "",
    }
    fp = fingerprint(cn["company"], cn["title"], cn["city"])
    posted_iso = p.posted_at.isoformat() if p.posted_at else None
    job, _ratio = _find_job_match(conn, p, cn)

    if job is not None:
        # Repost = reactivation of a gone job. Two live rows in one run are
        # multi-openings, not reposts (recount_reposts fixes the counter).
        is_repost = job["status"] == "gone"
        result: UpsertResult = "repost" if is_repost else "attached"

        # first_posted_at = min(existing, new)
        if posted_iso:
            if job["first_posted_at"]:
                new_first = min(job["first_posted_at"], posted_iso)
            else:
                new_first = posted_iso
        else:
            new_first = job["first_posted_at"]

        old_desc = job["description"] or ""
        new_desc = old_desc if len(old_desc) >= len(p.description) else p.description
        conn.execute(
            """UPDATE jobs SET status = 'active', last_seen_at = ?, first_posted_at = ?,
               description = ?, salary_min = COALESCE(salary_min, ?), salary_max = COALESCE(salary_max, ?),
               remote = COALESCE(remote, ?), title = ?, company = ?, city = ?
               WHERE id = ?""",
            (now, new_first, new_desc, p.salary_min, p.salary_max,
             None if p.remote is None else int(p.remote), p.title, p.company, p.city, job["id"]),
        )
        if new_desc != old_desc:  # the assessments rated the old text
            conn.execute("DELETE FROM assessments WHERE job_id = ?", (job["id"],))
        _insert_posting(conn, p, job["id"], now, posted_iso)
        return result

    cur = conn.execute(
        """INSERT INTO jobs (fingerprint, title, company, city, title_norm, company_norm, city_norm,
                             description, remote, salary_min, salary_max, first_posted_at,
                             first_seen_at, last_seen_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (fp, p.title, p.company, p.city, cn["title"], cn["company"], cn["city"],
         p.description, None if p.remote is None else int(p.remote),
         p.salary_min, p.salary_max, posted_iso, now, now),
    )
    _insert_posting(conn, p, cur.lastrowid, now, posted_iso)
    return "new"


def _insert_posting(conn: sqlite3.Connection, p: Posting, job_id: int, now: str, posted_iso: str | None) -> None:
    conn.execute(
        """INSERT INTO postings (job_id, source, source_kind, source_id, url, apply_url, title, company,
                                 location_raw, description, posted_at, first_seen_at, last_seen_at,
                                 status, raw_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
        (job_id, p.source, str(p.source_kind), p.source_id, p.url, p.apply_url, p.title, p.company,
         p.location_raw, p.description, posted_iso, now, now, json.dumps(p.raw, ensure_ascii=False, default=str)),
    )