"""Source adapters: protocol, HTTP client factory, Germany filter."""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from ..config import AppConfig, Settings
from ..models import Posting, SourceKind
from ..normalize import norm_city
from ..profile import Profile

GERMAN_CITIES = (
    "berlin", "hamburg", "münchen", "munich", "köln", "cologne", "frankfurt", "stuttgart",
    "düsseldorf", "leipzig", "dortmund", "essen", "bremen", "dresden", "hannover",
    "nürnberg", "nuremberg", "karlsruhe", "mannheim", "bonn", "münster", "aachen",
    "freiburg", "heidelberg", "potsdam", "augsburg", "wiesbaden", "kiel", "mainz", "regensburg",
)

_GERMANY_WORDS = re.compile(r"\b(germany|deutschland|emea)\b", re.IGNORECASE)


@dataclass
class SourceReport:
    """Per-run fetch accounting filled by every source adapter."""

    fetched: int = 0  # raw items returned by the source before any filtering
    yielded: int = 0  # postings actually emitted
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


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


def is_germany(location_raw: str, profile: Profile) -> bool:
    """ATS Germany filter: keep postings located in (or remote from) Germany.

    Exact city match after normalization (substring matching produced false
    positives like "essen" inside "Messenger"); "Remote - US" is rejected
    because it is not a German location; plain "Remote" is kept.
    """
    cities = {norm_city(c) for c in GERMAN_CITIES}
    cities |= {norm_city(loc.wo) for loc in profile.locations if norm_city(loc.wo)}
    parts = re.split(r"[,;/|]|\bor\b|\bund\b", location_raw, flags=re.IGNORECASE)
    for part in parts:
        normed = norm_city(part)
        if normed and normed in cities:
            return True
    if _GERMANY_WORDS.search(location_raw):
        return True
    return location_raw.strip().casefold() == "remote"


def build_sources(
    cfg: AppConfig, settings: Settings, client: httpx.Client, has_description: Callable[[str], bool] | None = None
) -> list[Source]:
    """Instantiate enabled sources only."""
    sources: list[Source] = []
    from . import arbeitsagentur, greenhouse, jobspy_source, lever, linkedin, personio

    if cfg.sources.arbeitsagentur.enabled:
        sources.append(arbeitsagentur.ArbeitsagenturSource(client, cfg.sources.arbeitsagentur, has_description))
    if cfg.sources.jobspy.enabled:
        sources.append(jobspy_source.JobSpySource(cfg.sources.jobspy))
    if cfg.sources.linkedin.enabled:
        sources.append(linkedin.LinkedInSource(cfg.sources.linkedin))
    if cfg.sources.greenhouse.enabled:
        sources.append(greenhouse.GreenhouseSource(client, cfg.sources.greenhouse))
    if cfg.sources.lever.enabled:
        sources.append(lever.LeverSource(client, cfg.sources.lever))
    if cfg.sources.personio.enabled:
        sources.append(personio.PersonioSource(client, cfg.sources.personio))
    return sources