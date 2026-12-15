"""kununu employer score and salary ranges (kind: scraper, through FlareSolverr).

kununu.com sits behind an AWS WAF JavaScript challenge: plain HTTP clients get a
"Human Verification" page, a real browser passes. Requests therefore go through
FlareSolverr (same transport as the Xing source), inside one FlareSolverr session so
the browser keeps the WAF token between requests. robots.txt disallows the search page
(`/*/search?*`); like the Xing source this module does not honour robots.txt, and it
fetches only one search page and one salary page per employer, cached for
`kununu.refresh_days`.

Data comes from the `__NEXT_DATA__` JSON of two pages:
- `/de/search?q=<name>`: `dehydratedState.queries[queryKey[0]=="profiles"]` -> profiles
- `/<country>/<slug>/gehalt`: `initialReduxState.salary.ranges` -> per-role salary ranges
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from .config import KununuCfg
from .flaresolverr import FlareSolverrError, flare_get, session_create, session_destroy
from .normalize import norm_company
from .util import dumps_json, utcnow

log = logging.getLogger(__name__)

BASE_URL = "https://www.kununu.com"
CHALLENGE_RETRY_SLEEP_S = 5.0
MATCH_MIN_RATIO = 90

# LLM-rated, visible jobs above the score threshold (shared with llm/salary.py)
QUALIFYING_JOBS_SQL = (
    "j.status = 'active' AND j.hidden = 0 AND j.blocked_reasons = '[]' AND j.llm_score IS NOT NULL "
    "AND j.final_score > :score_above AND j.company_norm != ''"
)


class KununuParseError(RuntimeError):
    """A kununu page lacks the expected embedded JSON."""


class KununuBlocked(RuntimeError):
    """kununu still answers with the AWS WAF challenge."""


@dataclass(frozen=True)
class KununuProfile:
    slug: str
    country: str
    name: str
    score: float | None
    reviews: int | None


@dataclass
class KununuReport:
    looked_up: int = 0
    not_found: int = 0
    errors: list[str] = field(default_factory=list)


def _next_data(html: str) -> dict:
    tag = BeautifulSoup(html, "html.parser").find("script", id="__NEXT_DATA__")
    if tag is None:
        raise KununuParseError("no __NEXT_DATA__")
    try:
        data = json.loads(tag.get_text())
    except ValueError as exc:
        raise KununuParseError("no __NEXT_DATA__") from exc
    if not isinstance(data, dict):
        raise KununuParseError("no __NEXT_DATA__")
    return data


def _dig(obj: object, *path: str) -> object:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def parse_search(html: str) -> list[KununuProfile]:
    queries = _dig(_next_data(html), "props", "pageProps", "dehydratedState", "queries")
    profiles_raw: list | None = None
    for query in queries if isinstance(queries, list) else []:
        key = query.get("queryKey") if isinstance(query, dict) else None
        if isinstance(key, list) and key and key[0] == "profiles":
            found = _dig(query, "state", "data", "profiles")
            profiles_raw = found if isinstance(found, list) else []
            break
    if profiles_raw is None:
        raise KununuParseError("no profiles query")
    out: list[KununuProfile] = []
    for p in profiles_raw:
        if not isinstance(p, dict) or not p.get("slug") or not p.get("name"):
            continue
        value = _dig(p, "score", "value")
        score = float(value) if isinstance(value, int | float) and value > 0 else None
        reviews = p.get("totalReviews")
        out.append(
            KununuProfile(
                slug=str(p["slug"]),
                country=str(p.get("countryCode") or "de"),
                name=str(p["name"]),
                score=score,
                reviews=reviews if isinstance(reviews, int) else None,
            )
        )
    return out


def best_match(company: str, profiles: list[KununuProfile]) -> KununuProfile | None:
    target = norm_company(company)
    if not target:
        return None
    best: tuple[tuple[float, bool, int], KununuProfile] | None = None
    for p in profiles:
        ratio = fuzz.token_set_ratio(norm_company(p.name), target)
        if ratio < MATCH_MIN_RATIO:
            continue
        key = (ratio, p.country == "de", p.reviews or 0)
        if best is None or key > best[0]:
            best = (key, p)
    return best[1] if best else None


def parse_salary_ranges(html: str) -> list[dict]:
    ranges = _dig(_next_data(html), "props", "initialReduxState", "salary", "ranges")
    out: list[dict] = []
    for r in ranges if isinstance(ranges, list) else []:
        if not isinstance(r, dict) or not r.get("jobRoleTitle"):
            continue
        out.append(
            {
                "role": r["jobRoleTitle"],
                "min": r.get("profileRangeMin"),
                "max": r.get("profileRangeMax"),
                "median": r.get("profileMedian"),
                "average": r.get("profileAverage"),
                "entries": r.get("profileNumberOfEntries"),
            }
        )
    return out


def _is_challenge(html: str) -> bool:
    return "gokuProps" in html and "__NEXT_DATA__" not in html


def _get(flaresolverr_url: str, session: str, url: str) -> str:
    html = flare_get(flaresolverr_url, url, session=session)
    if not _is_challenge(html):
        return html
    # the session browser now holds the aws-waf-token cookie: one more try
    time.sleep(CHALLENGE_RETRY_SLEEP_S)
    html = flare_get(flaresolverr_url, url, session=session)
    if _is_challenge(html):
        raise KununuBlocked("blocked by AWS WAF challenge")
    return html


def pending_companies(conn: sqlite3.Connection, cfg: KununuCfg) -> list[sqlite3.Row]:
    """Employers of qualifying jobs without a fresh lookup: never looked up first, then oldest."""
    if cfg.max_companies_per_run == 0:
        return []
    cutoff = (datetime.now(UTC) - timedelta(days=cfg.refresh_days)).isoformat(timespec="seconds")
    return conn.execute(
        f"""SELECT j.company_norm AS company_norm, MIN(j.company) AS company
            FROM jobs j LEFT JOIN kununu_companies k ON k.company_norm = j.company_norm
            WHERE {QUALIFYING_JOBS_SQL} AND (k.company_norm IS NULL OR k.fetched_at < :cutoff)
            GROUP BY j.company_norm
            ORDER BY (k.company_norm IS NULL) DESC, k.fetched_at ASC, MAX(j.final_score) DESC
            LIMIT :limit""",
        {"score_above": cfg.score_above, "cutoff": cutoff, "limit": cfg.max_companies_per_run},
    ).fetchall()


_UPSERT = """
INSERT INTO kununu_companies (company_norm, query, slug, country, name, score, reviews, salary_ranges_json, fetched_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(company_norm) DO UPDATE SET
  query = excluded.query, slug = excluded.slug, country = excluded.country, name = excluded.name,
  score = excluded.score, reviews = excluded.reviews, salary_ranges_json = excluded.salary_ranges_json,
  fetched_at = excluded.fetched_at
"""


def enrich_companies(
    conn: sqlite3.Connection,
    flaresolverr_url: str,
    cfg: KununuCfg,
    on_progress: Callable[[int, int], None] | None = None,
) -> KununuReport:
    """Look up the pending employers on kununu; a failed company stores nothing (retried next run).

    `on_progress(done, total)` is invoked after each employer (looked up or
    not), so a long lookup can report progress.
    """
    report = KununuReport()
    rows = pending_companies(conn, cfg)
    if not rows:
        return report
    try:
        session = session_create(flaresolverr_url)
    except FlareSolverrError as exc:
        report.errors.append(f"kununu: flaresolverr {exc}")
        return report
    try:
        first = True
        for done, row in enumerate(rows, start=1):
            company = row["company"]
            if not first:
                time.sleep(cfg.request_delay_s)
            first = False
            try:
                search_html = _get(
                    flaresolverr_url, session, f"{BASE_URL}/de/search?{urlencode({'q': company})}"
                )
                match = best_match(company, parse_search(search_html)) if search_html else None
                ranges: list[dict] = []
                if match is not None:
                    time.sleep(cfg.request_delay_s)
                    gehalt_html = _get(
                        flaresolverr_url, session, f"{BASE_URL}/{match.country}/{match.slug}/gehalt"
                    )
                    ranges = parse_salary_ranges(gehalt_html) if gehalt_html else []
            except FlareSolverrError as exc:
                report.errors.append(f"kununu: flaresolverr {exc}")
                break
            except KununuBlocked as exc:
                report.errors.append(f"kununu: {exc}")
                break
            except KununuParseError as exc:
                report.errors.append(f"kununu: {company}: {exc}")
                continue
            if match is None:
                values = (None, None, None, None, None)
                report.not_found += 1
            else:
                values = (match.slug, match.country, match.name, match.score, match.reviews)
            conn.execute(
                _UPSERT,
                (row["company_norm"], company, *values, dumps_json(ranges), utcnow()),
            )
            conn.commit()
            report.looked_up += 1
            if on_progress is not None:
                on_progress(done, len(rows))
    finally:
        try:
            session_destroy(flaresolverr_url, session)
        except FlareSolverrError as exc:
            log.warning("kununu: could not destroy FlareSolverr session: %s", exc)
    return report
