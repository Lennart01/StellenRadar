"""Draft a profile from a CV via the LLM."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..profile import LanguageLevel, Profile, SeniorityLevel
from .client import LLMClient
from .prompts import profile_draft_user_prompt


class ProfileDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_titles: list[str] = Field(default_factory=list)
    seniority: list[SeniorityLevel] = Field(default_factory=list)
    must_have: list[str | list[str]] = Field(default_factory=list)
    nice_to_have: list[str] = Field(default_factory=list)
    exclude_title_keywords: list[str] = Field(default_factory=list)
    exclude_companies: list[str] = Field(default_factory=list)
    block_zeitarbeit: bool = True
    min_salary_eur: int | None = None
    remote: Literal["any", "remote_only"] = "any"
    languages_german: LanguageLevel = "C1"
    languages_english: LanguageLevel = "C1"


def extract_cv_text(path: Path) -> str:
    """Extract plain text from a .pdf, .md or .txt CV."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    if suffix in (".md", ".txt"):
        return path.read_text(encoding="utf-8", errors="replace")
    raise ValueError("unsupported CV format")


def draft_profile(
    client: LLMClient,
    cv_text: str,
    *,
    search_wo: str | None = None,
    search_umkreis_km: int | None = None,
) -> Profile:
    """LLM-drafted profile merged onto the template defaults.

    `search_wo` / `search_umkreis_km` (when given) replace the LLM's guesses
    with the user's explicit location choices, since a CV carries no location.
    """
    draft = client.chat_json(
        [{"role": "user", "content": profile_draft_user_prompt(cv_text)}],
        ProfileDraft,
    )
    template = Profile()
    data = template.model_dump(mode="python")
    locations: list[dict] = []
    if search_wo:
        locations.append(
            {
                "wo": search_wo,
                "umkreis_km": search_umkreis_km if search_umkreis_km is not None else 50,
            }
        )
    data.update(
        target_titles=draft.target_titles or template.target_titles,
        seniority=draft.seniority or template.seniority,
        must_have=draft.must_have or template.must_have,
        nice_to_have=draft.nice_to_have,
        exclude_title_keywords=draft.exclude_title_keywords,
        exclude_companies=draft.exclude_companies,
        block_zeitarbeit=draft.block_zeitarbeit,
        min_salary_eur=draft.min_salary_eur,
        remote=draft.remote,
        languages={"german": draft.languages_german, "english": draft.languages_english},
        locations=locations,
    )
    return Profile.model_validate(data)