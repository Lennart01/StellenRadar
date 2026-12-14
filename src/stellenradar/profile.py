"""Profile model loaded from <data_dir>/profile.yaml."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

SeniorityLevel = Literal["student", "junior", "mid", "senior", "lead"]
LanguageLevel = Literal["A1", "A2", "B1", "B2", "C1", "C2", "native"]
RemotePolicy = Literal["any", "remote_only"]


class Location(BaseModel):
    wo: str
    umkreis_km: int = Field(default=50, ge=1)


class SearchQuery(BaseModel):
    was: str
    wo: str
    umkreis_km: int = Field(default=50, ge=1)


class Languages(BaseModel):
    german: LanguageLevel = "C1"
    english: LanguageLevel = "C1"


class Profile(BaseModel):
    name: str = ""
    cv_path: str = "cv.md"
    target_titles: list[str] = Field(default_factory=list)
    seniority: list[SeniorityLevel] = Field(default_factory=lambda: ["mid", "senior"])
    must_have: list[str | list[str]] = Field(default_factory=list)
    nice_to_have: list[str] = Field(default_factory=list)
    exclude_title_keywords: list[str] = Field(default_factory=list)
    exclude_companies: list[str] = Field(default_factory=list)
    block_zeitarbeit: bool = True
    min_salary_eur: int | None = None
    remote: RemotePolicy = "any"
    languages: Languages = Field(default_factory=Languages)
    locations: list[Location] = Field(default_factory=list)


def effective_searches(profile: Profile, max_titles: int | None = None) -> list[SearchQuery]:
    """One query per target title per location.

    Locations are profile.locations, deduped on `wo` (first spelling and radius
    kept). Titles are target_titles with parentheticals removed; an all-caps
    parenthetical of 2-6 letters (e.g. "SRE") is also kept as its own title.
    Titles are deduped case-insensitively and capped at `max_titles`.
    Without locations or titles the result is empty.
    """
    locations: list[Location] = []
    seen_wo: set[str] = set()
    for loc in profile.locations:
        key = loc.wo.casefold()
        if key not in seen_wo:
            seen_wo.add(key)
            locations.append(loc)
    titles: list[str] = []
    seen_titles: set[str] = set()
    for t in profile.target_titles:
        base = re.sub(r"\s*\([^)]*\)", "", t).strip()
        candidates = [base]
        m = re.search(r"\(([^)]*)\)", t)
        if m:
            abbr = m.group(1).strip()
            if 2 <= len(abbr) <= 6 and abbr.isupper() and abbr.isascii():
                candidates.append(abbr)
        for cand in candidates:
            if cand and cand.casefold() not in seen_titles:
                seen_titles.add(cand.casefold())
                titles.append(cand)
    if max_titles is not None:
        titles = titles[:max_titles]
    return [
        SearchQuery(was=title, wo=loc.wo, umkreis_km=loc.umkreis_km)
        for loc in locations
        for title in titles
    ]


def load_profile(data_dir: Path) -> Profile | None:
    """Load <data_dir>/profile.yaml; None when the file is missing."""
    path = data_dir / "profile.yaml"
    if not path.exists():
        return None
    with path.open("rb") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise TypeError(f"{path}: profile.yaml must contain a YAML mapping, got {type(raw).__name__}")
    return Profile.model_validate(raw)