"""Normalized posting schema shared by all sources."""

from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

MIN_DESCRIPTION_CHARS = 200
MAX_DESC_ATTEMPTS = 3  # detail-fetch attempts per posting before giving up


class SourceKind(StrEnum):
    api = "api"
    ats = "ats"
    scraper = "scraper"


class Posting(BaseModel):
    source: str  # arbeitsagentur|indeed|linkedin|greenhouse|lever|personio|xing|karriere_bw|stellenanzeigen
    source_kind: SourceKind
    source_id: str
    url: str
    apply_url: str | None = None
    title: str
    company: str
    city: str = ""
    location_raw: str = ""
    remote: bool | None = None
    description: str = ""  # always markdown
    posted_at: date | None = None
    salary_min: int | None = None
    salary_max: int | None = None
    raw: dict[str, Any] = Field(default_factory=dict)