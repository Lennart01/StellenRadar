"""Bundesagentur für Arbeit jobsuche API (kind: api)."""

from __future__ import annotations

import base64
import logging
import time
from collections.abc import Callable, Iterator

import httpx

from ..config import ArbeitsagenturCfg
from ..models import MAX_DESC_ATTEMPTS, Posting, SourceKind
from ..normalize import parse_date
from ..profile import Profile, effective_searches
from .base import SourceReport, get_with_retry

log = logging.getLogger(__name__)

BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
SEARCH_URL = f"{BASE}/pc/v6/jobs"
DETAIL_URL = f"{BASE}/pc/v4/jobdetails"
API_KEY = "jobboerse-jobsuche"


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
        for search in effective_searches(profile):
            yield from self._search(search.was, search.wo, search.umkreis_km, seen_refs, profile.block_zeitarbeit)

    def _search(
        self, was: str, wo: str, umkreis_km: int, seen_refs: set[str], block_zeitarbeit: bool
    ) -> Iterator[Posting]:
        params: dict[str, str | int] = {
            "was": was,
            "wo": wo,
            "umkreis": umkreis_km,
            "angebotsart": 1,
            "size": self._cfg.page_size,
        }
        if self._cfg.veroeffentlicht_seit_days is not None:
            params["veroeffentlichtseit"] = self._cfg.veroeffentlicht_seit_days
        if block_zeitarbeit:
            params["zeitarbeit"] = "false"
            params["pav"] = "false"
        page = 1
        while page <= self._cfg.max_pages:
            page_params = dict(params, page=page)
            try:
                resp = get_with_retry(self._client, SEARCH_URL, params=page_params, headers={"X-API-Key": API_KEY})
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                where = f"page {page}" if page > 1 else "search"
                self.report.errors.append(f"search '{was}' @ {wo} ({where}): {exc!r}")
                return
            ergebnisse = data.get("ergebnisliste")
            if not ergebnisse:
                return  # pages past the end omit the key
            self.report.fetched += len(ergebnisse)
            max_ergebnisse = data.get("maxErgebnisse") or 0
            for item in ergebnisse:
                ref = item.get("referenznummer")
                if not ref or ref in seen_refs:
                    continue
                seen_refs.add(ref)
                posting = self._map_item(item)
                if posting is not None:
                    self.report.yielded += 1
                    yield posting
            if max_ergebnisse and page * self._cfg.page_size >= max_ergebnisse:
                return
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
        city = ort_vals[0] if ort_vals else ""
        location_raw = ", ".join(ort_vals)
        remote_val = item.get("homeofficemoeglich")
        remote = True if remote_val else None

        salary_min = salary_max = None
        verg = (item.get("verguetungsangabe") or "").upper()
        if verg == "JAHRESGEHALT":
            salary_min = _as_int(item.get("gehaltsspanneVon"))
            salary_max = _as_int(item.get("gehaltsspanneBis"))
        elif verg == "MONATSGEHALT":  # unverified value; multiply by 12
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
        todo = [p for p in postings if self._should_fetch_detail(p)]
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


def _as_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None