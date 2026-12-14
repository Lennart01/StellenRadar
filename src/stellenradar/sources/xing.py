"""Xing job search via a FlareSolverr instance (kind: scraper).

Xing's robots.txt disallows /jobs/search, and the site sits behind Cloudflare.
Requests go through FlareSolverr (`request.get` on its /v1 endpoint), which
solves the challenge in a real browser. Location filtering happens server-side.

Search cards carry no description. `enrich_pending` reads the JobPosting
JSON-LD of each detail page (description, datePosted), rate-limited like
LinkedIn. Cards marked "Externes Job-Angebot" link to stellenanzeigen.de and
are skipped; the stellenanzeigen source covers them.
"""

from __future__ import annotations

import json
import logging
import random
import re
import sqlite3
import time
from collections.abc import Iterator
from urllib.parse import urlencode

import httpx

from ..config import XingCfg
from ..dedup import apply_description
from ..models import Posting, SourceKind
from ..normalize import html_to_md, parse_date, squeeze_blank_lines
from ..profile import Profile, effective_searches
from .base import SourceReport, pending_detail_rows

log = logging.getLogger(__name__)

BASE_URL = "https://www.xing.com"
SEARCH_URL = f"{BASE_URL}/jobs/search"
PAGE_SIZE = 20
DETAIL_SLEEP = (1.5, 3.5)
FLARESOLVERR_MAX_TIMEOUT_MS = 60_000
FLARESOLVERR_CLIENT_TIMEOUT_S = 90
_MORE_LOCATIONS = re.compile(r"\s*\+\s*-?\d+\s*weitere.*$")
_TRAILING_ID = re.compile(r"(\d+)$")


class XingSource:
    name = "xing"
    kind = SourceKind.scraper

    def __init__(self, cfg: XingCfg, flaresolverr_url: str) -> None:
        self._cfg = cfg
        self._flaresolverr_url = flaresolverr_url.rstrip("/")
        self.report = SourceReport()
        self._blocked = False

    def _fail(self, detail: str) -> None:
        self.report.errors.append(f"xing: flaresolverr {detail}")
        self._blocked = True

    def _flare_get(self, url: str) -> str | None:
        """HTML of `url` through FlareSolverr.

        None: FlareSolverr failed (error recorded, source stops for this run).
        "": Xing answered 404/410, i.e. the page does not exist (not a failure).
        """
        data: dict | None = None
        last_exc: Exception | None = None
        # one retry: a single FlareSolverr blip must not kill the whole source for the run
        for attempt in range(2):
            if attempt:
                time.sleep(2.0)
            try:
                resp = httpx.post(
                    f"{self._flaresolverr_url}/v1",
                    json={"cmd": "request.get", "url": url, "maxTimeout": FLARESOLVERR_MAX_TIMEOUT_MS},
                    timeout=FLARESOLVERR_CLIENT_TIMEOUT_S,
                )
                data = resp.json()
                last_exc = None
                break
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
        if last_exc is not None:
            self._fail(f"request failed: {last_exc!r}")
            return None
        solution = data.get("solution") if isinstance(data, dict) else None
        if not isinstance(solution, dict):
            solution = {}
        status = data.get("status") if isinstance(data, dict) else None
        if status == "ok" and solution.get("status") in (404, 410):
            return ""
        if status != "ok" or solution.get("status") != 200:
            message = data.get("message") if isinstance(data, dict) else None
            self._fail(str(message or f"status={status} http={solution.get('status')}"))
            return None
        body = solution.get("response")
        if not isinstance(body, str):
            self._fail("response without body")
            return None
        return body

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        self._blocked = False
        seen_ids: set[str] = set()
        external_skipped = 0
        first_request = True
        try:
            for search in effective_searches(profile, self._cfg.max_title_queries):
                for page in range(1, self._cfg.max_pages + 1):
                    if not first_request:
                        time.sleep(self._cfg.search_delay_s)
                    first_request = False
                    query = urlencode(
                        {"keywords": search.was, "location": search.wo, "radius": search.umkreis_km, "page": page}
                    )
                    html = self._flare_get(f"{SEARCH_URL}?{query}")
                    if html is None:
                        return
                    cards, external = parse_cards(html)
                    external_skipped += external
                    self.report.fetched += len(cards) + external
                    new_cards = [c for c in cards if c.source_id not in seen_ids]
                    for card in new_cards:
                        seen_ids.add(card.source_id)
                        self.report.yielded += 1
                        yield card
                    if len(cards) + external < PAGE_SIZE or not new_cards:
                        if page == self._cfg.max_pages and len(cards) + external >= PAGE_SIZE:
                            # a full page that yielded no new cards at max_pages: the crawl
                            # stopped early and later pages may hold unseen postings
                            self.report.truncated = True
                            self.report.warnings.append(
                                f"xing: max_pages={self._cfg.max_pages} reached for '{search.was}' in {search.wo}; crawl truncated"
                            )
                        break
                else:
                    # no break: every page was full, so more results exist beyond max_pages
                    self.report.truncated = True
                    self.report.warnings.append(
                        f"xing: max_pages={self._cfg.max_pages} reached for '{search.was}' in {search.wo}; crawl truncated"
                    )
        finally:
            if external_skipped:
                self.report.warnings.append(f"xing: {external_skipped} external partner cards skipped")

    def enrich_pending(self, conn: sqlite3.Connection, now: str) -> None:
        """Fill missing descriptions (and posting dates) for active Xing postings."""
        rows = pending_detail_rows(conn, self.name, self._cfg.detail_max_per_run, self.report)
        if not rows:
            return
        ok = 0
        blocked_before = self._blocked
        self._blocked = False  # a search failure must not kill detail fetches
        for i, row in enumerate(rows):
            if self._blocked:
                break
            if i:
                time.sleep(random.uniform(*DETAIL_SLEEP))
            html = self._flare_get(row["url"])
            if html is None:
                # FlareSolverr failure: _fail already recorded the reason; do not
                # burn attempts, the posting is retried next run.
                continue
            job = parse_job_posting(html)
            text = squeeze_blank_lines(html_to_md(str(job.get("description") or ""))) if job else ""
            if text and job is not None:
                apply_description(conn, row["id"], text)
                posted = parse_date(str(job.get("datePosted") or "")[:10])
                if posted is not None:
                    conn.execute("UPDATE postings SET posted_at = ? WHERE id = ?", (posted.isoformat(), row["id"]))
                    conn.execute(
                        """UPDATE jobs SET first_posted_at = CASE
                             WHEN first_posted_at IS NULL OR first_posted_at > ? THEN ? ELSE first_posted_at END
                           WHERE id = (SELECT job_id FROM postings WHERE id = ?)""",
                        (posted.isoformat(), posted.isoformat(), row["id"]),
                    )
                ok += 1
            else:
                conn.execute("UPDATE postings SET desc_attempts = desc_attempts + 1 WHERE id = ?", (row["id"],))
            conn.commit()
        self._blocked = blocked_before or self._blocked
        self.report.warnings.append(f"descriptions fetched: {ok}/{len(rows)}")


def parse_cards(html: str) -> tuple[list[Posting], int]:
    """(postings, external-card count) of a search page.

    External cards have no Xing job link; they are counted, not mapped.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    postings: list[Posting] = []
    external = 0
    for card in soup.select('article[data-testid="job-search-result"]'):
        link = card.select_one('a[href^="/jobs/"]')
        if link is None:
            external += 1
            continue
        path = str(link["href"]).split("?")[0].split("#")[0]
        m = _TRAILING_ID.search(path)
        title_tag = card.select_one('h2[data-testid="job-teaser-list-title"]')
        company_tag = card.find("p", class_=lambda c: bool(c) and "Company" in c)
        location_tag = card.find("div", class_=lambda c: bool(c) and "multi-location-display" in c)
        title = title_tag.get_text(strip=True) if title_tag else ""
        company = company_tag.get_text(strip=True) if company_tag else ""
        if m is None or not title or not company:
            continue
        location = _MORE_LOCATIONS.sub("", location_tag.get_text(" ", strip=True)) if location_tag else ""
        postings.append(
            Posting(
                source="xing",
                source_kind=SourceKind.scraper,
                source_id=f"xing-{m.group(1)}",
                url=f"{BASE_URL}{path}",
                title=title,
                company=company,
                city=location.split(",")[0].strip(),
                location_raw=location,
                description="",
                raw={},
            )
        )
    return postings, external


def parse_job_posting(html: str) -> dict | None:
    """The JobPosting JSON-LD object of a detail page, if any."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or script.get_text())
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None
