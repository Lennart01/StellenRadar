"""Greenhouse board API (kind: ats)."""

from __future__ import annotations

import html
from collections.abc import Iterator

import httpx

from ..config import GreenhouseCfg
from ..models import Posting, SourceKind
from ..normalize import html_to_md, parse_date
from ..profile import Profile
from .base import AreaFilter, QueryCoverage, SourceReport, get_with_retry, query_key

API = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"


class GreenhouseSource:
    name = "greenhouse"
    kind = SourceKind.ats

    def __init__(self, client: httpx.Client, cfg: GreenhouseCfg) -> None:
        self._client = client
        self._cfg = cfg
        self.report = SourceReport()

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        area = AreaFilter(profile, self.report, self.name, strict=True)
        planned: list[tuple[str, QueryCoverage]] = []
        for token in self._cfg.boards:
            key = query_key({"board": token})
            if key in self.report.queries:
                continue
            cov = self.report.queries.setdefault(key, QueryCoverage())
            planned.append((token, cov))
        for token, cov in planned:
            try:
                resp = get_with_retry(self._client, API.format(token=token), params={"content": "true"})
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                self.report.errors.append(f"{token}: {exc!r}")
                continue
            jobs = data.get("jobs") or []
            self.report.fetched += len(jobs)
            for job in jobs:
                if isinstance(job, dict) and job.get("id") is not None:
                    cov.seen.add(str(job["id"]))
            cov.complete = True
            for job in jobs:
                posting = self._map_job(job, token)
                if posting is None:
                    continue
                if not area.keep(posting):
                    continue
                self.report.yielded += 1
                yield posting
        area.finish()

    def _map_job(self, job: dict, token: str) -> Posting | None:
        job_id = job.get("id")
        title = (job.get("title") or "").strip()
        if job_id is None or not title:
            return None
        company = (job.get("company_name") or token).title()
        location = ((job.get("location") or {}).get("name") or "").strip()
        return Posting(
            source=self.name,
            source_kind=self.kind,
            source_id=str(job_id),
            url=job.get("absolute_url") or "",
            apply_url=None,
            title=title,
            company=company,
            city=location,
            location_raw=location,
            remote=None,
            description=html_to_md(html.unescape(job.get("content") or "")),
            posted_at=parse_date((job.get("first_published") or "")[:10]),
            salary_min=None,
            salary_max=None,
            raw=job,
        )