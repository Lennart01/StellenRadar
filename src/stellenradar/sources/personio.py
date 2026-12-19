"""Personio XML feed (kind: ats)."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
from defusedxml import ElementTree as DET

from ..config import PersonioCfg
from ..models import Posting, SourceKind
from ..normalize import html_to_md, parse_date
from ..profile import Profile
from .base import AreaFilter, QueryCoverage, SourceReport, get_with_retry, query_key


class PersonioSource:
    name = "personio"
    kind = SourceKind.ats

    def __init__(self, client: httpx.Client, cfg: PersonioCfg) -> None:
        self._client = client
        self._cfg = cfg
        self.report = SourceReport()

    def fetch(self, profile: Profile) -> Iterator[Posting]:
        self.report = SourceReport()
        area = AreaFilter(profile, self.report, self.name, strict=True)
        planned: list[tuple[str, QueryCoverage]] = []
        for sub in self._cfg.companies:
            key = query_key({"company": sub})
            if key in self.report.queries:
                continue
            cov = self.report.queries.setdefault(key, QueryCoverage())
            planned.append((sub, cov))
        for sub, cov in planned:
            url = f"https://{sub}.jobs.personio.de/xml"
            try:
                resp = get_with_retry(self._client, url, params={"language": "de"})
                resp.raise_for_status()
                root = DET.fromstring(resp.content)
            except (httpx.HTTPError, ValueError, DET.ParseError) as exc:
                self.report.errors.append(f"{sub}: {exc!r}")
                continue
            positions = list(root.iter("position"))
            self.report.fetched += len(positions)
            for pos in positions:
                pos_id = self._text(pos.find("id"))
                if pos_id:
                    cov.seen.add(pos_id)
            cov.complete = True
            for pos in positions:
                posting = self._map_position(pos, sub)
                if posting is None:
                    continue
                if not area.keep(posting):
                    continue
                self.report.yielded += 1
                yield posting
        area.finish()

    @staticmethod
    def _text(el: DET.Element | None) -> str:
        return (el.text or "").strip() if el is not None else ""

    def _map_position(self, pos: DET.Element, sub: str) -> Posting | None:
        pos_id = self._text(pos.find("id"))
        title = self._text(pos.find("name"))
        if not pos_id or not title:
            return None
        company = self._text(pos.find("subcompany")) or sub
        office = self._text(pos.find("office"))
        extra_offices = [self._text(o) for o in pos.iter("additionalOffices") for o in o.iter("office")]
        extra_offices = [o for o in extra_offices if o]
        location_parts = ([office] if office else []) + extra_offices
        location_raw = ", ".join(dict.fromkeys(location_parts))

        desc_parts = []
        jd_container = pos.find("jobDescriptions")
        if jd_container is not None:
            for jd in jd_container.iter("jobDescription"):
                name = self._text(jd.find("name"))
                value = self._text(jd.find("value"))
                if value:
                    desc_parts.append(f"## {name}\n" if name else "")
                    desc_parts.append(html_to_md(value))
        description = "\n".join(p for p in desc_parts if p).strip()

        return Posting(
            source=self.name,
            source_kind=self.kind,
            source_id=pos_id,
            url=f"https://{sub}.jobs.personio.de/job/{pos_id}",
            apply_url=self._text(pos.find("applyUrl")) or None,
            title=title,
            company=company,
            city=office,
            location_raw=location_raw,
            remote=None,
            description=description,
            posted_at=parse_date(self._text(pos.find("createdAt"))[:10]),
            salary_min=None,
            salary_max=None,
            raw={},
        )