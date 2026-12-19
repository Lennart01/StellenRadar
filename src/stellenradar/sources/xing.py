"""Xing job search (kind: scraper).

Xing's robots.txt disallows /jobs/search, and the site sits behind Cloudflare.
Requests go direct with Chrome TLS impersonation (curl_cffi) and
`Accept-Language: de-DE` (without it Xing renders "+ 0 more" instead of
"weitere"). Only when Xing answers a request with a Cloudflare challenge does
the source switch to FlareSolverr (`request.get` on its /v1 endpoint) for the
rest of the run. Location filtering happens server-side.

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

from ..config import XingCfg
from ..dedup import apply_description
from ..flaresolverr import FlareSolverrError, flare_get
from ..models import Posting, SourceKind
from ..normalize import html_to_md, parse_date, squeeze_blank_lines
from ..profile import Profile, SearchQuery, effective_searches
from .base import QueryCoverage, SourceReport, is_cloudflare_challenge, pending_detail_rows, query_key

log = logging.getLogger(__name__)

BASE_URL = "https://www.xing.com"
SEARCH_URL = f"{BASE_URL}/jobs/search"
PAGE_SIZE = 20
DETAIL_SLEEP = (1.5, 3.5)
_MORE_LOCATIONS = re.compile(r"\s*\+\s*-?\d+\s*weitere.*$")
_TRAILING_ID = re.compile(r"(\d+)$")
# remoteOption filter id from the search page's remoteOptions aggregation (probed
# 2026-12-15; the bare FULL_REMOTE value returns no cards)
REMOTE_OPTION = "FULL_REMOTE.050e26"


class XingSource:
    name = "xing"
    kind = SourceKind.scraper

    def __init__(self, cfg: XingCfg, flaresolverr_url: str) -> None:
        self._cfg = cfg
        self._flaresolverr_url = flaresolverr_url.rstrip("/")
        self.report = SourceReport()
        self._blocked = False
        self._use_flare = False

    def _new_session(self):
        """Fresh Chrome-impersonating session: no cookies carried between requests."""
        from curl_cffi.requests import Session

        session = Session(impersonate="chrome")
        session.headers.setdefault("Accept-Language", "de-DE,de;q=0.9,en;q=0.8")
        return session

    def _get(self, url: str) -> str | None:
        """HTML of `url`: direct first, FlareSolverr once Cloudflare challenged a request.

        None: failure (error recorded, source stops for this run).
        "": Xing answered 404/410, i.e. the page does not exist (not a failure).
        """
        if self._use_flare:
            return self._flare_get(url)
        session = self._new_session()
        try:
            resp = session.get(url, timeout=20)
        except Exception as exc:  # noqa: BLE001 - curl_cffi network errors vary by backend
            self.report.errors.append(f"xing: {url}: {exc!r}")
            self._blocked = True
            return None
        finally:
            session.close()
        code = resp.status_code
        if code == 200 and not is_cloudflare_challenge(resp.text):
            return resp.text
        if code in (404, 410):
            return ""
        if code in (403, 503) or code == 200:
            self._use_flare = True
            self.report.warnings.append("xing: Cloudflare challenge on direct request; using FlareSolverr")
            return self._flare_get(url)
        self.report.errors.append(f"xing: HTTP {code} for {url}")
        self._blocked = True
        return None

    def _fail(self, detail: str) -> None:
        self.report.errors.append(f"xing: flaresolverr {detail}")
        self._blocked = True

    def _flare_get(self, url: str) -> str | None:
        """HTML of `url` through FlareSolverr.

        None: FlareSolverr failed (error recorded, source stops for this run).
        "": Xing answered 404/410, i.e. the page does not exist (not a failure).
        """
        try:
            return flare_get(self._flaresolverr_url, url)
        except FlareSolverrError as exc:
            self._fail(str(exc))
            return None

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        self._blocked = False
        self._use_flare = False
        seen_ids: set[str] = set()
        external_skipped = 0
        first_request = True
        try:
            planned: list[tuple[SearchQuery, dict[str, object], QueryCoverage]] = []
            for search in effective_searches(profile, self._cfg.max_titles):
                params: dict[str, object] = {"keywords": search.was}
                if search.remote:
                    params.update(location="Germany", remoteOption=REMOTE_OPTION)
                else:
                    params.update(location=search.wo, radius=search.umkreis_km)
                key = query_key(params)
                if key in self.report.queries:
                    continue
                cov = self.report.queries.setdefault(key, QueryCoverage())
                planned.append((search, params, cov))
            for search, params, cov in planned:
                where = "Germany (remote)" if search.remote else search.wo
                for page in range(1, self._cfg.max_pages + 1):
                    if not first_request:
                        time.sleep(self._cfg.search_delay_s)
                    first_request = False
                    html = self._get(f"{SEARCH_URL}?{urlencode({**params, 'page': page})}")
                    if html is None:
                        return
                    cards, external = parse_cards(html)
                    if search.remote:
                        for card in cards:
                            card.remote = True
                    external_skipped += external
                    self.report.fetched += len(cards) + external
                    page_new = [c for c in cards if c.source_id not in cov.seen]
                    cov.seen.update(c.source_id for c in cards)
                    for card in page_new:
                        if card.source_id in seen_ids:
                            continue
                        seen_ids.add(card.source_id)
                        self.report.yielded += 1
                        yield card
                    if len(cards) + external < PAGE_SIZE or not page_new:
                        if page == self._cfg.max_pages and len(cards) + external >= PAGE_SIZE:
                            # a full page that yielded no new cards at max_pages: the crawl
                            # stopped early and later pages may hold unseen postings
                            self.report.truncated = True
                            self.report.warnings.append(
                                f"xing: max_pages={self._cfg.max_pages} reached for '{search.was}' in {where}; crawl truncated"
                            )
                        else:
                            cov.complete = True
                        break
                else:
                    # no break: every page was full, so more results exist beyond max_pages
                    self.report.truncated = True
                    self.report.warnings.append(
                        f"xing: max_pages={self._cfg.max_pages} reached for '{search.was}' in {where}; crawl truncated"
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
            html = self._get(row["url"])
            if self.report.progress_run_id is not None:
                from .. import progress

                progress.advance(self.report.progress_run_id, self.report.progress_step)
            if html is None:
                # Transport failure: the reason is already recorded; do not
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
