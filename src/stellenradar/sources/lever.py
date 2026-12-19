"""Lever postings API (kind: ats)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import httpx

from ..config import LeverCfg
from ..models import Posting, SourceKind
from ..normalize import html_to_md
from ..profile import Profile
from .base import AreaFilter, QueryCoverage, SourceReport, get_with_retry, query_key


class LeverSource:
    name = "lever"
    kind = SourceKind.ats

    def __init__(self, client: httpx.Client, cfg: LeverCfg) -> None:
        self._client = client
        self._cfg = cfg
        self.report = SourceReport()

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        area = AreaFilter(profile, self.report, self.name, strict=True)
        planned: list[tuple[str, QueryCoverage]] = []
        for entry in self._cfg.companies:
            key = query_key({"company": entry})
            if key in self.report.queries:
                continue
            cov = self.report.queries.setdefault(key, QueryCoverage())
            planned.append((entry, cov))
        for entry, cov in planned:
            eu = entry.startswith("eu:")
            company = entry[3:] if eu else entry
            host = "api.eu.lever.co" if eu else "api.lever.co"
            try:
                resp = get_with_retry(
                    self._client, f"https://{host}/v0/postings/{company}", params={"mode": "json"}
                )
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                self.report.errors.append(f"{entry}: {exc!r}")
                continue
            if not isinstance(data, list):
                # a renamed/removed slug can answer with an error payload instead of a
                # list; skipping silently would let a dead board hide in a healthy run
                self.report.errors.append(f"{entry}: unexpected response (not a list)")
                continue
            self.report.fetched += len(data)
            for item in data:
                if isinstance(item, dict) and item.get("id") is not None:
                    cov.seen.add(str(item["id"]))
            cov.complete = True
            for item in data:
                posting = self._map_posting(item, company)
                if posting is None:
                    continue
                if not area.keep(posting):
                    continue
                self.report.yielded += 1
                yield posting
        area.finish()

    def _map_posting(self, item: dict, company: str) -> Posting | None:
        posting_id = item.get("id")
        title = (item.get("text") or "").strip()
        if not posting_id or not title:
            return None
        categories = item.get("categories") or {}
        city = (categories.get("location") or "").strip()
        all_locations = categories.get("allLocations") or []
        location_raw = ", ".join(str(x) for x in all_locations) if all_locations else city
        workplace = item.get("workplaceType")
        remote = True if workplace == "remote" else None

        created_raw = item.get("createdAt")
        posted_at = None
        if isinstance(created_raw, (int, float)):
            try:
                posted_at = datetime.fromtimestamp(created_raw / 1000, tz=UTC).date()
            except (OverflowError, OSError, ValueError):
                posted_at = None

        parts = [item.get("descriptionPlain") or ""]
        for section in item.get("lists") or []:
            parts.append(f"## {section.get('text') or ''}\n")
            parts.append(html_to_md(section.get("content") or ""))
        parts.append(item.get("additionalPlain") or "")
        description = "\n".join(p for p in parts if p).strip()

        return Posting(
            source=self.name,
            source_kind=self.kind,
            source_id=str(posting_id),
            url=item.get("hostedUrl") or "",
            apply_url=item.get("applyUrl"),
            title=title,
            company=company.title(),
            city=city,
            location_raw=location_raw,
            remote=remote,
            description=description,
            posted_at=posted_at,
            salary_min=None,
            salary_max=None,
            raw=item,
        )