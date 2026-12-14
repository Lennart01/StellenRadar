"""Source adapters: protocol, HTTP client factory, Germany filter."""

from __future__ import annotations

import random
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Protocol

import httpx

from ..config import AppConfig, Settings
from ..models import MAX_DESC_ATTEMPTS, Posting, SourceKind
from ..normalize import norm_city
from ..profile import Profile

GERMAN_CITIES = (
    "berlin", "hamburg", "münchen", "munich", "köln", "cologne", "frankfurt", "stuttgart",
    "düsseldorf", "leipzig", "dortmund", "essen", "bremen", "dresden", "hannover",
    "nürnberg", "nuremberg", "karlsruhe", "mannheim", "bonn", "münster", "aachen",
    "freiburg", "heidelberg", "potsdam", "augsburg", "wiesbaden", "kiel", "mainz", "regensburg",
    # second tier: without these, ATS postings in these cities were silently dropped
    "tübingen", "ulm", "heilbronn", "pforzheim", "konstanz", "ingolstadt", "würzburg",
    "offenburg", "baden-baden", "rastatt", "reutlingen", "erlangen", "salzgitter", "wolfsburg",
    "rosenheim", "landshut", "görlitz", "zwickau", "chemnitz", "jena", "erfurt", "göttingen",
    "coburg", "bayreuth", "bamberg", "ansbach", "schweinfurt", "aschaffenburg", "worms",
    "speyer", "kaiserslautern", "trier", "koblenz", "siegen", "marburg", "giessen", "fulda",
    "kassel", "hamm", "bochum", "dortmund", "lübeck", "rostock", "schwerin", "greifswald",
    "cottbus", "erfurth", "weimar", "dessau", "halle", "magdeburg", "prenzlau", "angermünde",
    "neustrelitz", "demmin", "stargard", "greiz", "hoyerswerda", "bauzan", "bernburg",
    "naumburg",
)

_GERMANY_WORDS = re.compile(r"\b(germany|deutschland|emea)\b", re.IGNORECASE)


@dataclass
class SourceReport:
    """Per-run fetch accounting filled by every source adapter."""

    fetched: int = 0  # raw items returned by the source before any filtering
    yielded: int = 0  # postings actually emitted (dedup/classification happens later in the pipeline)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False  # crawl stopped at max_pages with more results pending


def pending_detail_rows(conn: sqlite3.Connection, source: str, limit: int, report: SourceReport) -> list[sqlite3.Row]:
    """Active postings of `source` still missing a description, oldest first.

    Appends a warning to `report` when more rows are pending than `limit` allows.
    """
    where = (
        "FROM postings p JOIN jobs j ON j.id = p.job_id "
        "WHERE p.source = ? AND p.status = 'active' AND p.description = '' "
        "AND p.desc_attempts < ? AND j.description = ''"
    )
    rows = conn.execute(
        f"SELECT p.id, p.url, p.source_id {where} ORDER BY p.id ASC LIMIT ?",
        (source, MAX_DESC_ATTEMPTS, limit),
    ).fetchall()
    if rows:
        total = conn.execute(f"SELECT COUNT(*) {where}", (source, MAX_DESC_ATTEMPTS)).fetchone()[0]
        if total > len(rows):
            report.warnings.append(f"{source}: {total - len(rows)} more descriptions pending")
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
        flaresolverr_url = settings.FLARESOLVERR_URL or cfg.sources.xing.flaresolverr_url
        sources.append(xing.XingSource(cfg.sources.xing, flaresolverr_url))
    if cfg.sources.greenhouse.enabled:
        sources.append(greenhouse.GreenhouseSource(client, cfg.sources.greenhouse))
    if cfg.sources.lever.enabled:
        sources.append(lever.LeverSource(client, cfg.sources.lever))
    if cfg.sources.personio.enabled:
        sources.append(personio.PersonioSource(client, cfg.sources.personio))
    return sources