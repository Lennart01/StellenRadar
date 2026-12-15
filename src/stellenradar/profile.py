"""Profile model loaded from <data_dir>/profile.yaml."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

SeniorityLevel = Literal["student", "junior", "mid", "senior", "lead"]
LanguageLevel = Literal["A1", "A2", "B1", "B2", "C1", "C2", "native"]
RemotePolicy = Literal["any", "remote_only"]


MAX_RADIUS_KM = 200


class Location(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wo: str
    umkreis_km: int = Field(default=50, ge=1, le=MAX_RADIUS_KM)


class SearchQuery(BaseModel):
    """One source query. remote=True: Germany-wide, fully-remote jobs only (no wo/radius)."""

    was: str
    wo: str = ""
    umkreis_km: int | None = None
    remote: bool = False


class Languages(BaseModel):
    model_config = ConfigDict(extra="forbid")

    german: LanguageLevel = "C1"
    english: LanguageLevel = "C1"


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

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


def search_titles(profile: Profile, max_titles: int | None = None) -> list[str]:
    """Search titles: target_titles with parentheticals removed, deduped case-insensitively.

    An all-caps parenthetical of 2-6 letters (e.g. "SRE") is also kept as its own
    title. `max_titles` caps the number of target_titles entries used; the
    abbreviation of an entry does not use up a slot.
    """
    titles: list[str] = []
    seen_titles: set[str] = set()
    used = 0
    for t in profile.target_titles:
        if max_titles is not None and used >= max_titles:
            break
        base = re.sub(r"\s*\([^)]*\)", "", t).strip()
        candidates = [base]
        m = re.search(r"\(([^)]*)\)", t)
        if m:
            abbr = m.group(1).strip()
            if 2 <= len(abbr) <= 6 and abbr.isupper() and abbr.isascii():
                candidates.append(abbr)
        added = False
        for cand in candidates:
            if cand and cand.casefold() not in seen_titles:
                seen_titles.add(cand.casefold())
                titles.append(cand)
                added = True
        used += added
    return titles


def effective_searches(profile: Profile, max_titles: int | None = None) -> list[SearchQuery]:
    """One query per search title per location, plus remote queries for remote_only.

    Locations are profile.locations, deduped on `wo` (first spelling and radius
    kept). Titles come from search_titles(profile, max_titles). With
    `remote: remote_only` every title also gets one Germany-wide remote query, so
    locations are optional there. Without titles the result is empty.
    """
    locations: list[Location] = []
    seen_wo: set[str] = set()
    for loc in profile.locations:
        key = loc.wo.casefold()
        if key not in seen_wo:
            seen_wo.add(key)
            locations.append(loc)
    titles = search_titles(profile, max_titles)
    searches = [
        SearchQuery(was=title, wo=loc.wo, umkreis_km=loc.umkreis_km)
        for loc in locations
        for title in titles
    ]
    if profile.remote == "remote_only":
        searches += [SearchQuery(was=title, remote=True) for title in titles]
    return searches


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