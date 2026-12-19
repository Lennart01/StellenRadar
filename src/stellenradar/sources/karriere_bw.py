"""Karriere Baden-Württemberg job-search API (kind: api).

Land BW's career portal: every field of work, BW only by construction, so no
keyword or location query; postings outside the profile's search area are
dropped client-side (geo.SearchArea). The API pages five listings at a time and
ignores size parameters; the full stock (~160 listings) is fetched on every run,
so absence from a complete crawl is real liveness evidence.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator

import httpx

from ..config import KarriereBwCfg
from ..models import MAX_DESC_ATTEMPTS, MIN_DESCRIPTION_CHARS, Posting, SourceKind
from ..normalize import html_to_md, squeeze_blank_lines
from ..profile import Profile
from .base import AreaFilter, QueryCoverage, SourceReport, cap_details, get_with_retry, query_key

log = logging.getLogger(__name__)

API_URL = "https://karriere.baden-wuerttemberg.de/api/job-search"
DEFAULT_COMPANY = "Land Baden-Württemberg"
PAGE_SLEEP_S = 0.2
DETAIL_SLEEP_S = 0.3


class KarriereBwSource:
    name = "karriere_bw"
    kind = SourceKind.api

    def __init__(
        self,
        client: httpx.Client,
        cfg: KarriereBwCfg,
        detail_attempts: Callable[[str, str], int | None] | None = None,
    ) -> None:
        self._client = client
        self._cfg = cfg
        self._detail_attempts = detail_attempts
        self.report = SourceReport()
        self.failed_details: list[str] = []

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        area = AreaFilter(profile, self.report, self.name)
        try:
            yield from self._crawl(area)
        finally:
            area.finish()

    def _crawl(self, area: AreaFilter) -> Iterator[Posting]:
        seen_ids: set[str] = set()
        cov = self.report.queries.setdefault(query_key({"stock": "all"}), QueryCoverage())
        for page in range(1, self._cfg.max_pages + 1):
            if page > 1:
                time.sleep(PAGE_SLEEP_S)
            try:
                resp = get_with_retry(self._client, API_URL, params={"page": page})
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                self.report.errors.append(f"page {page}: {exc!r}")
                return  # partial crawl: the pipeline must not mark absent postings gone
            listings = data.get("listings") if isinstance(data, dict) else None
            if not isinstance(listings, list):
                self.report.errors.append(f"page {page}: unexpected response shape")
                return
            self.report.fetched += len(listings)
            for item in listings:
                if isinstance(item, dict) and item.get("id") is not None:
                    cov.seen.add(str(item["id"]))
                posting = self._map_item(item)
                if posting is None or posting.source_id in seen_ids:
                    continue
                seen_ids.add(posting.source_id)
                if not area.keep(posting):
                    continue
                self.report.yielded += 1
                yield posting
            pagination = data.get("pagination")
            if not (isinstance(pagination, dict) and pagination.get("has_next")):
                cov.complete = True
                return
        # same handling as every paged source: a truncated crawl is a warning, and it
        # proves nothing about the postings it did not reach (no mark_gone evidence)
        self.report.truncated = True
        self.report.warnings.append(
            f"karriere_bw: max_pages={self._cfg.max_pages} reached before the last page; crawl truncated"
        )

    def _map_item(self, item: object) -> Posting | None:
        if not isinstance(item, dict):
            return None
        job_id = item.get("id")
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        if job_id is None or not title or not url:
            return None
        location = str(item.get("location") or "").strip()
        return Posting(
            source=self.name,
            source_kind=self.kind,
            source_id=str(job_id),
            url=url,
            title=title,
            company=str(item.get("department") or "").strip() or DEFAULT_COMPANY,
            city=location,
            location_raw=location,
            description=_listing_description(item),
            posted_at=None,
            raw=item,
        )

    def enrich_descriptions(self, postings: list[Posting]) -> None:
        """Replace the listing summary with the detail page text, skipping stored postings.

        A failed fetch leaves the description empty so the next run retries, until
        MAX_DESC_ATTEMPTS attempts are used up; then the listing summary is kept.
        A detail page with too little text keeps the listing summary. source_ids of
        failed fetches are collected in `failed_details`.
        """
        self.failed_details = []
        pending = [p for p in postings if self._should_fetch(p)]
        todo = cap_details(pending, self._cfg.detail_max_per_run, self.report, self.name)
        for posting in pending[len(todo):]:
            # past the cap: store without text so the next run fetches the detail page
            # (a stored description would mark the posting as done)
            posting.description = ""
        for i, posting in enumerate(todo):
            if i:
                time.sleep(DETAIL_SLEEP_S)
            try:
                resp = get_with_retry(self._client, posting.url)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                self.report.warnings.append(f"detail {posting.source_id}: {exc!r}")
                attempts = (
                    self._detail_attempts(self.name, posting.source_id) or 0 if self._detail_attempts else 0
                )
                if attempts + 1 >= MAX_DESC_ATTEMPTS:
                    self.report.warnings.append(
                        f"detail {posting.source_id}: giving up after {MAX_DESC_ATTEMPTS} attempts, "
                        "keeping listing summary"
                    )
                else:
                    posting.description = ""
                self.failed_details.append(posting.source_id)
                continue
            text = parse_detail(resp.text)
            if len(text) >= MIN_DESCRIPTION_CHARS:
                posting.description = text

    def _should_fetch(self, posting: Posting) -> bool:
        if self._detail_attempts is None:
            return True
        attempts = self._detail_attempts(self.name, posting.source_id)
        return attempts is not None and attempts < MAX_DESC_ATTEMPTS


def parse_detail(html: str) -> str:
    """Job text of a detail page: the <article> element, else <main>, else <body>."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    node = soup.find("article") or soup.find("main") or soup.body
    if node is None:
        return ""
    return squeeze_blank_lines(html_to_md(node.decode_contents()))


def _listing_description(item: dict) -> str:
    lines: list[str] = []

    def add(label: str, value: object) -> None:
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value if v)
        if value:
            lines.append(f"{label}: {value}" if label else str(value))

    add("", item.get("text"))
    add("Tätigkeitsfeld", item.get("field_of_activity"))
    add("Vergütung", item.get("compensation_short"))
    add("Beschäftigungsart", item.get("employment_type"))
    add("Beschäftigungsdauer", item.get("employment_duration"))
    add("Beschäftigungsumfang", item.get("employment_scopes"))
    add("Bewerbungsfrist", item.get("application_deadline"))
    add("Eintritt", item.get("start_date"))
    return "\n".join(lines)
