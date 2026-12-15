"""JobSpy scraper source (indeed) — kind: scraper.

LinkedIn is handled by sources.linkedin (own guest-API source with 429 retry);
JobSpy's LinkedIn scraper cannot be configured to retry and stops on the first
429. Per-site errors land in self.report and thus in the run record.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Iterator
from typing import Any

import pandas as pd

from ..config import JobSpyCfg
from ..models import Posting, SourceKind
from ..profile import Profile, SearchQuery, effective_searches
from .base import SourceReport

log = logging.getLogger(__name__)


def _clean(value: Any) -> Any:
    """Convert pandas NaN/NaT to None; pass everything else through."""
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    if value is pd.NaT:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


class JobSpySource:
    name = "jobspy"
    kind = SourceKind.scraper

    def __init__(self, cfg: JobSpyCfg) -> None:
        self._cfg = cfg
        self.report = SourceReport()

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        from jobspy import scrape_jobs  # imported lazily: heavy dependency

        self.report = SourceReport()
        searches = effective_searches(profile, self._cfg.max_titles)
        for i, search in enumerate(searches):
            if i:
                time.sleep(self._cfg.search_delay_s)
            df = self._scrape_with_retry(scrape_jobs, search)
            self.report.fetched += len(df)
            for row in df.itertuples(index=False):
                posting = self._map_row(row, search.remote)
                if posting is not None:
                    self.report.yielded += 1
                    yield posting

    def _scrape_with_retry(self, scrape_jobs: Any, search: SearchQuery) -> pd.DataFrame:
        empty = pd.DataFrame()
        if search.remote:
            where: dict[str, Any] = {"location": "Germany", "is_remote": True}
        else:
            where = {"location": search.wo, "distance": max(5, round((search.umkreis_km or 50) / 1.609))}

        def run(sites: list[str]) -> tuple[pd.DataFrame, dict[str, str], list[str]]:
            try:
                df = scrape_jobs(
                    site_name=sites,
                    search_term=search.was,
                    **where,
                    results_wanted=self._cfg.results_wanted,
                    hours_old=self._cfg.hours_old,
                    country_indeed="Germany",
                    description_format="markdown",
                    fetch_description=False,  # indeed returns descriptions in search results
                    verbose=0,
                    proxies=self._cfg.proxies or None,
                )
            except Exception as exc:  # noqa: BLE001 - jobspy raises per-site inside df.attrs
                self.report.errors.append(f"{','.join(sites)}: {exc!r}")
                return empty, {}, []
            if df is None:
                return empty, {}, []
            attrs = df.attrs or {}
            errors = {str(k): str(v) for k, v in (attrs.get("errors") or {}).items()}
            warnings = [str(w) for w in (attrs.get("warnings") or [])]
            return df, errors, warnings

        df, errors, warnings = run(self._cfg.sites)
        for site, err in errors.items():
            self.report.errors.append(f"{site}: {err}")
        for warning in warnings:
            self.report.warnings.append(warning)
        if errors:
            # Retry failed sites once after a pause; keep only the retry errors.
            time.sleep(30)
            retry_sites = list(errors)
            retry_df, retry_errors, retry_warnings = run(retry_sites)
            for site, err in retry_errors.items():
                self.report.errors.append(f"{site}: {err}")
            for warning in retry_warnings:
                self.report.warnings.append(warning)
            if not retry_df.empty:
                combined = pd.concat([df, retry_df], ignore_index=True) if not df.empty else retry_df
                # the failed site may return partial results AND an error: the retry
                # then re-fetches the same jobs. Dedupe on id so fetched counts and
                # the run record do not double-count them.
                if "id" in combined.columns:
                    combined = combined.drop_duplicates(subset=["id"], keep="first")
                df = combined
        return df

    def _map_row(self, row: Any, remote_search: bool = False) -> Posting | None:
        title = _clean(getattr(row, "title", None))
        company = _clean(getattr(row, "company", None))
        if not title or not company:
            return None
        title = str(title).strip()
        company = str(company).strip()
        location = str(_clean(getattr(row, "location", None)) or "")
        site = str(_clean(getattr(row, "site", None)) or "indeed")
        job_id = _clean(getattr(row, "id", None))
        if job_id is None:
            return None

        salary_min = salary_max = None
        currency = str(_clean(getattr(row, "currency", None)) or "")
        if currency == "EUR":
            amount_min = _clean(getattr(row, "min_amount", None))
            amount_max = _clean(getattr(row, "max_amount", None))
            interval = str(_clean(getattr(row, "interval", None)) or "")
            # factors match jobspy's own annual_factor (jobspy/model.py)
            mult = {"yearly": 1, "monthly": 12, "hourly": 2080, "daily": 260, "weekly": 52}.get(interval)
            if mult:
                salary_min = int(amount_min * mult) if amount_min is not None else None
                salary_max = int(amount_max * mult) if amount_max is not None else None

        posted_raw = _clean(getattr(row, "date_posted", None))
        posted_at = None
        if posted_raw is not None:
            try:
                posted_at = pd.Timestamp(posted_raw).date()
            except (ValueError, TypeError):
                posted_at = None

        remote_raw = _clean(getattr(row, "is_remote", None))
        remote = bool(remote_raw) if remote_raw is not None else None
        if remote_search:
            remote = True  # the query asked for remote jobs only

        return Posting(
            source=site,
            source_kind=self.kind,
            source_id=str(job_id),
            url=str(_clean(getattr(row, "job_url", None)) or ""),
            apply_url=_clean(getattr(row, "job_url_direct", None)),
            title=title,
            company=company,
            city=location.split(",")[0].strip(),
            location_raw=location,
            remote=remote,
            description=str(_clean(getattr(row, "description", None)) or ""),
            posted_at=posted_at,
            salary_min=salary_min,
            salary_max=salary_max,
            raw={},
        )