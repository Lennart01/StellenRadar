"""Source adapters: protocol, HTTP client factory, shared helpers."""

from __future__ import annotations

import json
import random
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from ..config import AppConfig, Settings
from ..geo import SearchArea
from ..models import MAX_DESC_ATTEMPTS, Posting, SourceKind
from ..profile import Profile


def is_cloudflare_challenge(html: str) -> bool:
    """True when `html` is a Cloudflare interstitial instead of the requested page."""
    return any(m in html for m in ("Attention Required! | Cloudflare", "Just a moment...", "cf-chl"))


@dataclass
class QueryCoverage:
    """One planned search of a run: what it returned and whether it reached the end."""

    # source_ids of every result item, before mapping drops, area filter and cross-query dedup
    seen: set[str] = field(default_factory=set)
    # ran to the end of its result list without error or truncation
    complete: bool = False


@dataclass
class SourceReport:
    """Per-run fetch accounting filled by every source adapter."""

    fetched: int = 0  # raw items returned by the source before any filtering
    yielded: int = 0  # postings actually emitted (dedup/classification happens later in the pipeline)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False  # crawl stopped at max_pages with more results pending
    # Planned searches by query_key; empty: source gives no absence evidence.
    queries: dict[str, QueryCoverage] = field(default_factory=dict)
    # Live progress for the Runs page (set by the pipeline when it reports this
    # source's fetch); optional because adapters are constructed in tests.
    progress_run_id: int | None = None
    progress_step: str = "fetch"


def query_key(params: Mapping[str, object]) -> str:
    """Stable identity of one search: its request parameters without paging."""
    return json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)


class AreaFilter:
    """Fetch-time search-area filter for sources whose site ignores location.

    Drops a posting only when the area rule says it is outside (geo.SearchArea);
    unknown locations pass, except on global boards (`strict`, ATS sources), where
    an unknown place needs a Germany or remote word. `finish()` reports the drops.
    """

    def __init__(self, profile: Profile, report: SourceReport, label: str, *, strict: bool = False) -> None:
        self._area = SearchArea.from_profile(profile)
        self._report = report
        self._label = label
        self._strict = strict
        self.skipped = 0

    def keep(self, posting: Posting) -> bool:
        location = posting.location_raw or posting.city
        if self._area.contains(location, posting.remote, strict=self._strict) is False:
            self.skipped += 1
            return False
        return True

    def finish(self) -> None:
        if self.skipped:
            self._report.warnings.append(f"{self._label}: {self.skipped} postings outside the search area skipped")


def pending_detail_rows(
    conn: sqlite3.Connection, source: str, limit: int | None, report: SourceReport
) -> list[sqlite3.Row]:
    """Active postings of `source` still missing a description, oldest first.

    Jobs blocked as outside the search area are skipped: their description is not
    needed. Appends a warning to `report` when more rows are pending than `limit`
    allows (None: no limit).
    """
    where = (
        "FROM postings p JOIN jobs j ON j.id = p.job_id "
        "WHERE p.source = ? AND p.status = 'active' AND p.description = '' "
        "AND p.desc_attempts < ? AND j.description = '' "
        "AND j.blocked_reasons NOT LIKE '%\"outside_area\"%'"
    )
    rows = conn.execute(
        f"SELECT p.id, p.url, p.source_id {where} ORDER BY p.id ASC LIMIT ?",
        (source, MAX_DESC_ATTEMPTS, -1 if limit is None else limit),
    ).fetchall()
    if rows:
        total = conn.execute(f"SELECT COUNT(*) {where}", (source, MAX_DESC_ATTEMPTS)).fetchone()[0]
        if total > len(rows):
            report.warnings.append(f"{source}: {total - len(rows)} more descriptions pending")
    if report.progress_run_id is not None:
        from .. import progress

        progress.add_total(report.progress_run_id, report.progress_step, len(rows))
    return rows


class Source(Protocol):
    name: str
    kind: SourceKind
    report: SourceReport

    def fetch(self, profile: Profile) -> Iterator[Posting]: ...


def make_http_client() -> httpx.Client:
    return httpx.Client(
        timeout=30,
        headers={"User-Agent": "StellenRadar/0.1"},
        transport=httpx.HTTPTransport(retries=2),
        follow_redirects=True,
    )


def get_with_retry(client: httpx.Client, url: str, *, max_attempts: int = 4, **kwargs) -> httpx.Response:
    """GET with retries on transport errors and 429/502/503/504.

    Waits Retry-After seconds (capped at 60) when the response carries one,
    otherwise exponential backoff with jitter. Returns the last response when a
    response exists (caller does raise_for_status()); re-raises the transport
    error when there was none.
    """
    last_response: httpx.Response | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = client.get(url, **kwargs)
        except httpx.TransportError:
            if attempt == max_attempts:
                raise
            time.sleep(min(2**attempt, 30) + random.uniform(0, 1))
            continue
        last_response = resp
        if resp.status_code not in (429, 502, 503, 504) or attempt == max_attempts:
            return resp
        retry_after = resp.headers.get("Retry-After")
        wait: float | None = None
        if retry_after:
            try:
                wait = min(float(retry_after), 60.0)
            except ValueError:
                wait = None
        if wait is None:
            wait = min(2**attempt, 30) + random.uniform(0, 1)
        time.sleep(wait)
    assert last_response is not None  # loop returns or raises on every path
    return last_response


def cap_details(todo: list[Posting], limit: int | None, report: SourceReport, source: str) -> list[Posting]:
    """The first `limit` postings of a detail-fetch queue (None: all), warning about the rest."""
    if limit is not None and len(todo) > limit:
        report.warnings.append(f"{source}: {len(todo) - limit} more descriptions pending")
        return todo[:limit]
    return todo


def build_sources(
    cfg: AppConfig,
    settings: Settings,
    client: httpx.Client,
    detail_attempts: Callable[[str, str], int | None] | None = None,
) -> list[Source]:
    """Instantiate enabled sources only.

    `detail_attempts(source, source_id)` tells API sources whether a detail fetch
    is still needed: None when the posting is stored with a non-empty
    description, else the stored desc_attempts (0 for an unstored posting).
    """
    sources: list[Source] = []
    from . import (
        arbeitsagentur,
        greenhouse,
        jobspy_source,
        karriere_bw,
        lever,
        linkedin,
        personio,
        stellenanzeigen,
        xing,
    )

    if cfg.sources.arbeitsagentur.enabled:
        sources.append(arbeitsagentur.ArbeitsagenturSource(client, cfg.sources.arbeitsagentur, detail_attempts))
    if cfg.sources.karriere_bw.enabled:
        sources.append(karriere_bw.KarriereBwSource(client, cfg.sources.karriere_bw, detail_attempts))
    if cfg.sources.jobspy.enabled:
        sources.append(jobspy_source.JobSpySource(cfg.sources.jobspy))
    if cfg.sources.linkedin.enabled:
        sources.append(linkedin.LinkedInSource(cfg.sources.linkedin))
    if cfg.sources.stellenanzeigen.enabled:
        sources.append(stellenanzeigen.StellenanzeigenSource(cfg.sources.stellenanzeigen))
    if cfg.sources.xing.enabled:
        sources.append(xing.XingSource(cfg.sources.xing, settings.FLARESOLVERR_URL))
    # ATS sources crawl a fixed list of boards: an empty list is nothing to crawl.
    if cfg.sources.greenhouse.enabled and cfg.sources.greenhouse.boards:
        sources.append(greenhouse.GreenhouseSource(client, cfg.sources.greenhouse))
    if cfg.sources.lever.enabled and cfg.sources.lever.companies:
        sources.append(lever.LeverSource(client, cfg.sources.lever))
    if cfg.sources.personio.enabled and cfg.sources.personio.companies:
        sources.append(personio.PersonioSource(client, cfg.sources.personio))
    return sources