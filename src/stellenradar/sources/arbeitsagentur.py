"""Bundesagentur für Arbeit jobsuche API (kind: api)."""

from __future__ import annotations

import base64
import logging
import re
import time
from collections.abc import Callable, Iterator

import httpx

from ..config import ArbeitsagenturCfg
from ..models import MAX_DESC_ATTEMPTS, Posting, SourceKind
from ..normalize import parse_date
from ..profile import Profile, SearchQuery, effective_searches
from .base import QueryCoverage, SourceReport, cap_details, get_with_retry, query_key

log = logging.getLogger(__name__)

BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
SEARCH_URL = f"{BASE}/pc/v6/jobs"
DETAIL_URL = f"{BASE}/pc/v4/jobdetails"
API_KEY = "jobboerse-jobsuche"
# angebotsart: 1 = Arbeit, 4 = Ausbildung/duales Studium, 34 = Praktikum/Trainee/Werkstudent
ANGEBOTSART_JOB = 1
ANGEBOTSART_STUDENT = (4, 34)
# homeoffice facet: prozentual_100 = fully remote (probed 2026-12-15; arbeitszeit=ho is dead)
HOMEOFFICE_REMOTE = "prozentual_100"


def angebotsarten(profile: Profile) -> list[int]:
    """BA offer types for the profile's seniority: jobs always, training/internships for students."""
    arten = [ANGEBOTSART_JOB]
    if "student" in profile.seniority:
        arten.extend(ANGEBOTSART_STUDENT)
    return arten


class ArbeitsagenturSource:
    name = "arbeitsagentur"
    kind = SourceKind.api

    def __init__(
        self,
        client: httpx.Client,
        cfg: ArbeitsagenturCfg,
        detail_attempts: Callable[[str, str], int | None] | None = None,
    ) -> None:
        self._client = client
        self._cfg = cfg
        self._detail_attempts = detail_attempts
        self.report = SourceReport()
        self.failed_details: list[str] = []

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        seen_refs: set[str] = set()
        planned: list[tuple[SearchQuery, int]] = []
        for search in effective_searches(profile, self._cfg.max_titles):
            for angebotsart in angebotsarten(profile):
                if self._cfg.veroeffentlicht_seit_days is None:
                    params = self._params(search, angebotsart, profile.block_zeitarbeit)
                    key = query_key({k: v for k, v in params.items() if k != "size"})
                    if key in self.report.queries:
                        continue
                    self.report.queries.setdefault(key, QueryCoverage())
                planned.append((search, angebotsart))
        for search, angebotsart in planned:
            yield from self._search(search, angebotsart, seen_refs, profile.block_zeitarbeit)

    def _params(self, search: SearchQuery, angebotsart: int, block_zeitarbeit: bool) -> dict[str, str | int]:
        params: dict[str, str | int] = {
            "was": search.was,
            "angebotsart": angebotsart,
            "size": self._cfg.page_size,
        }
        if search.remote:
            params["homeoffice"] = HOMEOFFICE_REMOTE  # no wo: Germany-wide
        else:
            params["wo"] = search.wo
            if search.umkreis_km is not None:
                params["umkreis"] = search.umkreis_km
        if self._cfg.veroeffentlicht_seit_days is not None:
            params["veroeffentlichtseit"] = self._cfg.veroeffentlicht_seit_days
        if block_zeitarbeit:
            params["zeitarbeit"] = "false"
            params["pav"] = "false"
        return params

    def _search(
        self, search: SearchQuery, angebotsart: int, seen_refs: set[str], block_zeitarbeit: bool
    ) -> Iterator[Posting]:
        was = search.was
        wo = "Deutschland (remote)" if search.remote else search.wo
        params = self._params(search, angebotsart, block_zeitarbeit)
        key = query_key({k: v for k, v in params.items() if k != "size"})
        cov = self.report.queries.get(key)
        page = 1
        fetched = 0  # this search only: report.fetched accumulates over all searches
        while page <= self._cfg.max_pages:
            page_params = dict(params, page=page)
            try:
                resp = get_with_retry(self._client, SEARCH_URL, params=page_params, headers={"X-API-Key": API_KEY})
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                where = f"page {page}" if page > 1 else "search"
                self.report.errors.append(f"search '{was}' @ {wo} ({where}): {exc!r}")
                # The error is recorded, not raised: this search ends here and the
                # run's accounting (errors + zero yield) already surfaces the failure.
                return
            ergebnisse = data.get("ergebnisliste")
            if not ergebnisse:
                if cov is not None:
                    cov.complete = True
                return  # pages past the end omit the key
            self.report.fetched += len(ergebnisse)
            fetched += len(ergebnisse)
            max_ergebnisse = data.get("maxErgebnisse") or 0
            for item in ergebnisse:
                ref = item.get("referenznummer")
                if ref and cov is not None:
                    cov.seen.add(str(ref))
                if not ref or ref in seen_refs:
                    continue
                seen_refs.add(ref)
                posting = self._map_item(item)
                if posting is not None:
                    self.report.yielded += 1
                    yield posting
            # stop on what was ACTUALLY fetched, not on the requested page_size: the
            # gateway may cap `size` below our request, and an early stop reported as
            # healthy would let the pipeline ghost-mark the unfetched postings.
            if max_ergebnisse and fetched >= max_ergebnisse:
                if cov is not None:
                    cov.complete = True
                return
            if page == self._cfg.max_pages:
                # max_pages exhausted with results still ahead: a truncated crawl
                # proves nothing about the postings it did not reach.
                self.report.truncated = True
            page += 1

    def _map_item(self, item: dict) -> Posting | None:
        ref = str(item.get("referenznummer") or "")
        title = (item.get("stellenangebotsTitel") or "").strip()
        company = (item.get("firma") or "").strip()
        if not title or not company:
            return None
        locations = item.get("stellenlokationen") or []
        ort_vals = []
        city = ""
        for loc in locations:
            ort = ((loc.get("adresse") or {}).get("ort") or "").strip()
            if ort:
                ort_vals.append(ort)
        first_ort = ort_vals[0] if ort_vals else ""
        city = _metro_city(first_ort)
        location_raw = ", ".join(ort_vals)
        remote_val = item.get("homeofficemoeglich")
        # tri-state: True (home office allowed), False (explicitly no), None (field absent)
        remote = True if remote_val else (False if remote_val is False else None)

        salary_min = salary_max = None
        verg = (item.get("verguetungsangabe") or "").upper()
        if verg == "JAHRESGEHALT":
            salary_min = _as_int(item.get("gehaltsspanneVon"))
            salary_max = _as_int(item.get("gehaltsspanneBis"))
        elif verg == "MONATSGEHALT":  # UNVERIFIED: assumes the span is monthly and multiplies by 12.
            # Confirm against a live BA posting with a monthly salary before trusting these.
            lo = _as_int(item.get("gehaltsspanneVon"))
            hi = _as_int(item.get("gehaltsspanneBis"))
            salary_min = lo * 12 if lo is not None else None
            salary_max = hi * 12 if hi is not None else None

        return Posting(
            source=self.name,
            source_kind=self.kind,
            source_id=ref,
            url=f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{ref}",
            apply_url=item.get("externeURL"),
            title=title,
            company=company,
            city=city,
            location_raw=location_raw,
            remote=remote,
            description="",  # filled via details endpoint below
            posted_at=parse_date(item.get("datumErsteVeroeffentlichung")),
            salary_min=salary_min,
            salary_max=salary_max,
            raw=item,
        )

    def fetch_details(self, posting: Posting) -> str:
        """Fetch the plain-text description for one posting."""
        token = base64.urlsafe_b64encode(posting.source_id.encode()).decode().rstrip("=")
        try:
            resp = get_with_retry(self._client, f"{DETAIL_URL}/{token}", headers={"X-API-Key": API_KEY})
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            self.report.warnings.append(f"detail {posting.source_id}: {exc!r}")
            return ""
        return (data.get("stellenangebotsBeschreibung") or "").strip()

    def enrich_descriptions(self, postings: list[Posting]) -> None:
        """Fill descriptions sequentially, skipping postings stored with one or out of attempts.

        source_ids whose fetch returned nothing are collected in `failed_details`.
        """
        self.failed_details = []
        todo = cap_details(
            [p for p in postings if self._should_fetch_detail(p)],
            self._cfg.detail_max_per_run,
            self.report,
            self.name,
        )
        for i, posting in enumerate(todo):
            if i:
                time.sleep(0.3)
            posting.description = self.fetch_details(posting)
            if not posting.description:
                self.failed_details.append(posting.source_id)

    def _should_fetch_detail(self, posting: Posting) -> bool:
        if self._detail_attempts is None:
            return True
        attempts = self._detail_attempts(self.name, posting.source_id)
        return attempts is not None and attempts < MAX_DESC_ATTEMPTS


# "Poing bei München" / "Taufkirchen, Kreis München" are Munich metro towns. Other portals
# list the same opening under the metro city, so BA must normalize to it as well or the
# fingerprints never match and one opening becomes two jobs.
_SUBURB_PATTERNS = (
    re.compile(r"\s+bei\s+([A-Za-zÄÖÜäöüß][\wÄÖÜäöüß\- ]*)$"),
    re.compile(r",\s*kr(?:eis)?\s+([A-Za-zÄÖÜäöüß][\wÄÖÜäöüß\- ]*)$", re.IGNORECASE),
    re.compile(r",\s*landkreis\s+([A-Za-zÄÖÜäöüß][\wÄÖÜäöüß\- ]*)$", re.IGNORECASE),
)


def _metro_city(ort: str) -> str:
    """The metro city a suburb belongs to, or the ort itself."""
    # match the suburb patterns on the FULL ort first: "Taufkirchen, Kreis München"
    # only yields its metro city when the comma split happens afterwards.
    for pattern in _SUBURB_PATTERNS:
        m = pattern.search(ort)
        if m:
            metro = m.group(1).strip()
            if metro:
                return metro
    return ort.split(",")[0].strip()


def _as_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None