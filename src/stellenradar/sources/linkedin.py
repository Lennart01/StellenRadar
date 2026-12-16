"""LinkedIn guest-API source with 429 retry and per-posting description fetch (kind: scraper).

Replaces JobSpy's LinkedIn scraper: JobSpy pages 10 at a time, calls fail() and
breaks on any non-200 (LinkedIn throttles aggressively with 429) and never
retries. This source retries 429s quickly on a fresh session, rotates proxies when
configured, and fetches full descriptions from the guest jobPosting endpoint.
"""

from __future__ import annotations

import itertools
import logging
import random
import sqlite3
import time
from collections.abc import Iterator
from datetime import date
from typing import TYPE_CHECKING

from ..config import LinkedInCfg
from ..models import Posting, SourceKind
from ..normalize import html_to_md
from ..profile import Profile, effective_searches
from .base import SourceReport, pending_detail_rows

if TYPE_CHECKING:
    from curl_cffi.requests import Response as LiResponse

log = logging.getLogger(__name__)

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
PAGE_SIZE = 10
MAX_ATTEMPTS = 8
MAX_CONSECUTIVE_THROTTLED = 3
RETRY_SLEEP = (1.5, 3.5)
DETAIL_SLEEP = (1.5, 3.5)
REMOTE_WORKPLACE = "2"  # f_WT: 1 on-site, 2 remote, 3 hybrid


class LinkedInSource:
    name = "linkedin"
    kind = SourceKind.scraper

    def __init__(self, cfg: LinkedInCfg) -> None:
        self._cfg = cfg
        self.report = SourceReport()
        self._blocked = False
        self._throttle_streak = 0  # consecutive requests that stayed 429 through all attempts
        self._throttled = False  # the last _get returned None because of 429 exhaustion
        self._proxy_cycle = itertools.cycle(cfg.proxies) if cfg.proxies else itertools.cycle([None])

    def _new_session(self):
        """Fresh Chrome-impersonating session: no cookies carried between requests."""
        from curl_cffi.requests import Session

        session = Session(impersonate="chrome", allow_redirects=False)
        session.headers.setdefault("Accept-Language", "de-DE,de;q=0.9,en;q=0.8")
        return session

    def _proxies(self) -> dict[str, str] | None:
        proxy = next(self._proxy_cycle)
        if proxy is None:
            return None
        return {"http": proxy, "https": proxy}

    def _get(self, url: str, params: dict[str, object] | None = None) -> LiResponse | None:
        """GET on a fresh session per attempt, short 429 retries. None when throttled or failed.

        LinkedIn answers a random share of guest-API requests with 429, independent per
        request, so one exhausted request is not a block: `_throttled` tells the caller.
        Only MAX_CONSECUTIVE_THROTTLED exhausted requests in a row block the source.
        """
        self._throttled = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            session = self._new_session()
            try:
                resp = session.get(url, params=params, timeout=20, proxies=self._proxies())
            except Exception as exc:  # noqa: BLE001 - curl_cffi network errors vary by backend
                self.report.errors.append(f"{url}: {exc!r}")
                return None
            finally:
                session.close()
            if resp.status_code == 200:
                self._throttle_streak = 0
                return resp
            if resp.status_code == 429:
                if attempt == MAX_ATTEMPTS:
                    self._throttled = True
                    self._throttle_streak += 1
                    if self._throttle_streak >= MAX_CONSECUTIVE_THROTTLED:
                        self.report.errors.append(
                            f"429 on {MAX_CONSECUTIVE_THROTTLED} consecutive requests "
                            f"({MAX_ATTEMPTS} attempts each); aborting linkedin for this run"
                        )
                        self._blocked = True
                    return None
                time.sleep(random.uniform(*RETRY_SLEEP))
                continue
            self.report.errors.append(f"{resp.status_code} for {url}")
            return None
        return None  # unreachable; keeps type checker happy

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        self._blocked = False
        self._throttle_streak = 0
        seen_ids: set[str] = set()
        searches = effective_searches(profile, self._cfg.max_titles)
        for i, search in enumerate(searches):
            if self._blocked:
                break
            if i:
                time.sleep(self._cfg.search_delay_s)
            params: dict[str, object] = {"keywords": search.was, "f_TPR": f"r{self._cfg.hours_old * 3600}"}
            if search.remote:
                params.update(location="Germany", f_WT=REMOTE_WORKPLACE)
            else:
                params.update(location=search.wo, distance=max(5, round((search.umkreis_km or 50) / 1.609)))
            start = 0
            collected = 0
            while start < 1000 and collected < self._cfg.results_wanted:
                if self._blocked:
                    break
                resp = self._get(SEARCH_URL, dict(params, start=start))
                if resp is None:
                    if self._throttled and not self._blocked:
                        # a crawl that skipped a page must not age out unseen postings
                        self.report.truncated = True
                        self.report.warnings.append(
                            f"linkedin: page start={start} for '{search.was}' throttled "
                            f"(429 x{MAX_ATTEMPTS}); search truncated"
                        )
                    break
                cards = self._parse_cards(resp.text)
                self.report.fetched += len(cards)
                new_cards = [c for c in cards if str(c.get("data-entity-urn", "")).split(":")[-1] not in seen_ids]
                for card in new_cards:
                    if not str(card.get("data-entity-urn", "")):
                        continue
                    seen_ids.add(str(card.get("data-entity-urn", "")).split(":")[-1])
                    posting = self._map_card(card, search.remote)
                    if posting is None:
                        continue
                    collected += 1
                    self.report.yielded += 1
                    yield posting
                    if collected >= self._cfg.results_wanted:
                        break
                if not cards or len(cards) < PAGE_SIZE:
                    break
                start += PAGE_SIZE

    @staticmethod
    def _parse_cards(html: str) -> list[object]:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        return soup.find_all(class_="base-search-card")

    def _map_card(self, card, remote_search: bool = False) -> Posting | None:
        title_tag = card.find("h3", class_="base-search-card__title")
        company_tag = card.find("h4", class_="base-search-card__subtitle")
        location_tag = card.find("span", class_="job-search-card__location")
        job_id = str(card.get("data-entity-urn", "")).split(":")[-1]
        if title_tag is None or company_tag is None or location_tag is None or not job_id:
            return None
        title = title_tag.get_text(strip=True)
        company = company_tag.get_text(strip=True)
        location = location_tag.get_text(strip=True)
        if not title or not company:
            return None
        time_tag = card.find("time")
        posted_at = None
        if time_tag is not None:
            try:
                posted_at = date.fromisoformat(str(time_tag["datetime"]))
            except (TypeError, KeyError, ValueError):
                posted_at = None
        text = f"{title} {location}".casefold()
        return Posting(
            source=self.name,
            source_kind=self.kind,
            source_id=f"li-{job_id}",
            url=f"https://www.linkedin.com/jobs/view/{job_id}",
            title=title,
            company=company,
            city=location.split(",")[0].strip(),
            location_raw=location,
            remote=True if remote_search or "remote" in text else None,
            description="",
            posted_at=posted_at,
            raw={},
        )

    def enrich_pending(self, conn: sqlite3.Connection, now: str) -> None:
        """Fill missing descriptions for active LinkedIn postings (rate-limited)."""
        rows = pending_detail_rows(conn, self.name, self._cfg.detail_max_per_run, self.report)
        if not rows:
            return
        ok = 0
        throttled = 0
        blocked_before = self._blocked
        self._blocked = False  # a search throttle must not kill detail fetches
        self._throttle_streak = 0
        for i, row in enumerate(rows):
            if self._blocked:
                break
            if i:
                time.sleep(random.uniform(*DETAIL_SLEEP))
            job_id = row["source_id"].removeprefix("li-")
            resp = self._get(DETAIL_URL.format(job_id=job_id))
            if self.report.progress_run_id is not None:
                from .. import progress

                progress.advance(self.report.progress_run_id, self.report.progress_step)
            if resp is None:
                # A throttle (or network error) is not the posting's fault: do not
                # burn desc_attempts; the next run retries.
                throttled += 1 if self._throttled else 0
                continue
            text = self._parse_detail(resp.text)
            if text:
                from ..dedup import apply_description

                apply_description(conn, row["id"], text)
                conn.commit()
                ok += 1
            else:
                conn.execute("UPDATE postings SET desc_attempts = desc_attempts + 1 WHERE id = ?", (row["id"],))
                conn.commit()
        self._blocked = blocked_before or self._blocked
        suffix = f" ({throttled} throttled)" if throttled else ""
        self.report.warnings.append(f"descriptions fetched: {ok}/{len(rows)}{suffix}")

    @staticmethod
    def _parse_detail(html: str) -> str:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "html.parser")
        div = soup.find(class_="show-more-less-html__markup")
        if div is None:
            return ""
        return html_to_md(div.decode_contents()).strip()