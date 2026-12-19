"""stellenanzeigen.de search-page scraper (kind: scraper).

General job portal that also runs the job markets of South German regional
newspapers. Cloudflare-protected, so requests use curl_cffi with Chrome
impersonation like the LinkedIn source. The site ignores `locationText` and
`radius`; the location suggest endpoint that yields a `locationId` is behind a
Cloudflare challenge, so results are filtered client-side with the profile's
search area (geo.SearchArea: radius around each location, unknown places kept).

Search cards carry no description. `enrich_pending` fetches the job ad from the
iframe that the detail page embeds, rate-limited like LinkedIn.
"""

from __future__ import annotations

import logging
import random
import re
import sqlite3
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING
from urllib.parse import urljoin

from ..config import StellenanzeigenCfg
from ..dedup import apply_description
from ..models import Posting, SourceKind
from ..normalize import html_to_md, squeeze_blank_lines
from ..profile import Profile, search_titles
from .base import (
    AreaFilter,
    QueryCoverage,
    SourceReport,
    is_cloudflare_challenge,
    pending_detail_rows,
    query_key,
)

if TYPE_CHECKING:
    from curl_cffi.requests import Response as SaResponse

log = logging.getLogger(__name__)

BASE_URL = "https://www.stellenanzeigen.de"
SEARCH_URL = f"{BASE_URL}/suche/"
DETAIL_SLEEP = (1.5, 3.5)
_SLUG_ID = re.compile(r"-(sde-\d+|\d+)/?$")
BLOCKED_MESSAGE = "stellenanzeigen: blocked by Cloudflare"


class StellenanzeigenSource:
    name = "stellenanzeigen"
    kind = SourceKind.scraper

    def __init__(self, cfg: StellenanzeigenCfg) -> None:
        self._cfg = cfg
        self.report = SourceReport()
        self._blocked = False

    def _new_session(self):
        """Fresh Chrome-impersonating session: no cookies carried between requests."""
        from curl_cffi.requests import Session

        session = Session(impersonate="chrome")
        session.headers.setdefault("Accept-Language", "de-DE,de;q=0.9,en;q=0.8")
        return session

    def _get(self, url: str, params: dict[str, object] | None = None) -> str | None:
        """GET body text.

        None: block or failure (error recorded, source stops for this run).
        "": the page does not exist (404/410), not a failure.
        429 and 5xx get one retry after Retry-After (default 5 s, capped at 60 s).
        """
        for attempt in (1, 2):
            session = self._new_session()
            try:
                resp: SaResponse = session.get(url, params=params, timeout=20)
            except Exception as exc:  # noqa: BLE001 - curl_cffi network errors vary by backend
                self.report.errors.append(f"stellenanzeigen: {url}: {exc!r}")
                self._blocked = True
                return None
            finally:
                session.close()
            code = resp.status_code
            if code == 200:
                if is_cloudflare_challenge(resp.text):
                    self.report.errors.append(BLOCKED_MESSAGE)
                    self._blocked = True
                    return None
                return resp.text
            if code == 403:
                self.report.errors.append(BLOCKED_MESSAGE)
                self._blocked = True
                return None
            if code in (404, 410):
                return ""
            if (code == 429 or code >= 500) and attempt == 1:
                time.sleep(_retry_after(resp))
                continue
            break
        self.report.errors.append(f"stellenanzeigen: HTTP {code} for {url}")
        self._blocked = True
        return None

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        self._blocked = False
        area = AreaFilter(profile, self.report, self.name)
        try:
            yield from self._crawl(search_titles(profile, self._cfg.max_titles), area)
        finally:
            area.finish()

    def _crawl(self, titles: list[str], area: AreaFilter) -> Iterator[Posting]:
        seen_ids: set[str] = set()
        first_request = True
        planned: list[tuple[str, QueryCoverage]] = []
        for title in titles:
            key = query_key({"fulltext": title})
            if key in self.report.queries:
                continue
            cov = self.report.queries.setdefault(key, QueryCoverage())
            planned.append((title, cov))
        for title, cov in planned:
            for page in range(1, self._cfg.max_pages + 1):
                if not first_request:
                    time.sleep(self._cfg.search_delay_s)
                first_request = False
                html = self._get(SEARCH_URL, {"fulltext": title, "page": page})
                if html is None:
                    return
                if html == "":
                    cov.complete = True
                    break  # search page does not exist: nothing more for this title
                cards = parse_cards(html)
                self.report.fetched += len(cards)
                page_new = [c for c in cards if c.source_id not in cov.seen]
                cov.seen.update(c.source_id for c in cards)
                for card in page_new:
                    if card.source_id in seen_ids:
                        continue
                    seen_ids.add(card.source_id)
                    if not area.keep(card):
                        continue
                    self.report.yielded += 1
                    yield card
                if not page_new:
                    if page == self._cfg.max_pages and len(cards) > 0:
                        # a full page that yielded no new cards at max_pages: the crawl
                        # stopped early and later pages may hold unseen postings
                        self.report.truncated = True
                        self.report.warnings.append(
                            f"stellenanzeigen: max_pages={self._cfg.max_pages} reached for '{title}'; crawl truncated"
                        )
                    else:
                        cov.complete = True
                    break
            else:
                # no break: every page brought new cards, so more results may exist beyond max_pages
                self.report.truncated = True
                self.report.warnings.append(
                    f"stellenanzeigen: max_pages={self._cfg.max_pages} reached for '{title}'; crawl truncated"
                )

    def enrich_pending(self, conn: sqlite3.Connection, now: str) -> None:
        """Fill missing descriptions for active stellenanzeigen postings (rate-limited)."""
        rows = pending_detail_rows(conn, self.name, self._cfg.detail_max_per_run, self.report)
        if not rows:
            return
        ok = 0
        blocked_before = self._blocked
        self._blocked = False  # a search block must not kill detail fetches
        for i, row in enumerate(rows):
            if self._blocked:
                break
            if i:
                time.sleep(random.uniform(*DETAIL_SLEEP))
            page = self._get(row["url"])
            if self.report.progress_run_id is not None:
                from .. import progress

                progress.advance(self.report.progress_run_id, self.report.progress_step)
            if page is None:
                continue  # blocked/network failure: not the posting's fault, retried next run
            ad_html: str | None = ""  # "" (missing page or no iframe) burns an attempt below
            if page:
                ad_url = ad_iframe_url(page)
                ad_html = self._get(ad_url) if ad_url else ""
                if ad_html is None:
                    continue
            text = parse_ad(ad_html) if ad_html else ""
            if text:
                apply_description(conn, row["id"], text)
                ok += 1
            else:
                conn.execute("UPDATE postings SET desc_attempts = desc_attempts + 1 WHERE id = ?", (row["id"],))
            conn.commit()
        self._blocked = blocked_before or self._blocked
        self.report.warnings.append(f"descriptions fetched: {ok}/{len(rows)}")


def _retry_after(resp) -> float:
    """Seconds to wait before the retry: Retry-After capped at 60, else 5."""
    try:
        return min(float(resp.headers.get("Retry-After") or ""), 60.0)
    except ValueError:
        return 5.0


def parse_cards(html: str) -> list[Posting]:
    """Postings for every job card of a search page; each card is listed once."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    postings: list[Posting] = []
    seen: set[str] = set()
    for link in soup.select("a.jat-position-title-link"):
        href = str(link.get("href") or "")
        card = link.find_parent(class_="jat-wrapper")
        if card is None or not href.startswith("/job/"):
            continue
        source_id = _source_id(card, href)
        company_tag = card.select_one(".jat-company-name-text")
        location_tag = card.select_one(".jat-locations-text")
        title = link.get_text(strip=True)
        company = company_tag.get_text(strip=True) if company_tag else ""
        if not source_id or source_id in seen or not title or not company:
            continue
        seen.add(source_id)
        location = location_tag.get_text(strip=True) if location_tag else ""
        postings.append(
            Posting(
                source="stellenanzeigen",
                source_kind=SourceKind.scraper,
                source_id=source_id,
                url=urljoin(BASE_URL, href),
                title=title,
                company=company,
                city=location.split(",")[0].strip(),
                location_raw=location,
                description="",
                raw={},
            )
        )
    return postings


def _source_id(card, href: str) -> str:
    """Job id of a card: the wrapper's data-jobid ("SDE-132488", "16428433"), else the slug tail."""
    job_id = str(card.get("data-jobid") or "").strip().lower()
    if job_id:
        return job_id
    m = _SLUG_ID.search(href)
    return m.group(1) if m else ""


def ad_iframe_url(detail_html: str) -> str | None:
    """URL of the iframe that renders the job ad on a detail page."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(detail_html, "html.parser")
    iframe = soup.find("iframe", attrs={"data-testid": "qa-job-ad-iframe"})
    src = str(iframe.get("src") or "") if iframe is not None else ""
    return urljoin(BASE_URL, src) if src else None


def parse_ad(ad_html: str) -> str:
    """Markdown text of the job-ad iframe document (tracking pixels and logos removed)."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(ad_html, "html.parser")
    for tag in soup(["script", "style", "noscript", "img"]):
        tag.decompose()
    for anchor in soup.find_all("a"):
        if not anchor.get_text(strip=True):
            anchor.decompose()
    body = soup.body or soup
    return squeeze_blank_lines(html_to_md(body.decode_contents()))
