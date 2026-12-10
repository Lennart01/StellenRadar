"""Hard blockers: rules applied before the LLM sees a job."""

from __future__ import annotations

import re
import sqlite3

from ..normalize import norm_company
from ..profile import Profile

STAFFING_AGENCIES = (
    "randstad", "adecco", "manpower", "persona service", "orizon", "hays", "gulp",
    "amadeus fire", "brunel", "dis ag", "tempton", "arwa", "piening", "timepartner",
    "academic work", "experis", "akkodis", "modis", "ferchau", "bindan", "jobactive",
    "start people",
)

_ZEITARBEIT_DESC = re.compile(
    r"(?i)\b(arbeitnehmerüberlassung|zeitarbeit|personaldienstleister|im auftrag unseres kunden|für unseren kunden)\b"
)

# seniority classification, in this order; first match wins
_SENIORITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("student", re.compile(r"werkstudent|praktikum|praktikant|\bintern\b|internship|ausbildung|azubi|duales studium|abschlussarbeit|thesis|bachelorand|masterand")),
    ("lead", re.compile(r"\blead\b|principal|\bstaff\b|head of|leiter|leitung")),
    ("senior", re.compile(r"senior|\bsr\b|erfahren")),
    ("junior", re.compile(r"junior|\bjr\b|einsteiger|graduate|trainee|absolvent")),
]

LANG_ORDER = {"none": 0, "A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}


def _term_pattern(term: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w])" + re.escape(term) + r"(?![\w])", re.IGNORECASE)


def _classify_seniority(title_norm: str) -> tuple[set[str], bool]:
    """Return (class set, matched). Parenthesized match -> {mid, cls}."""
    for cls, pattern in _SENIORITY_PATTERNS:
        m = pattern.search(title_norm)
        if not m:
            continue
        start, end = m.span()
        before = title_norm[:start]
        after = title_norm[end:]
        in_parens = "(" in before and ")" in after
        if in_parens:
            return {cls, "mid"}, True
        return {cls}, True
    return set(), False


def pre_blockers(job: sqlite3.Row, profile: Profile) -> list[str]:
    """Blockers computable without the LLM. Each returns a reason string."""
    reasons: list[str] = []
    title_norm = job["title_norm"]
    company_norm = job["company_norm"]
    description = job["description"] or ""

    # zeitarbeit
    if profile.block_zeitarbeit and (
        any(agency in company_norm for agency in STAFFING_AGENCIES) or _ZEITARBEIT_DESC.search(description)
    ):
        reasons.append("zeitarbeit")

    # seniority
    classes, matched = _classify_seniority(title_norm)
    if matched and not (classes & set(profile.seniority)):
        reasons.append(f"seniority:{min(classes)}")

    # must_have (only with a substantial description)
    if len(description) >= 300:
        haystack = f"{title_norm}\n{description}".casefold()
        for item in profile.must_have:
            alternatives = item if isinstance(item, list) else [item]
            if not any(_term_pattern(alt).search(haystack) for alt in alternatives):
                reasons.append("missing:" + "|".join(alternatives))

    # excluded titles
    for kw in profile.exclude_title_keywords:
        if kw.casefold() in title_norm:
            reasons.append(f"excluded_title:{kw}")

    # excluded companies
    if any(norm_company(x) == company_norm for x in profile.exclude_companies):
        reasons.append("excluded_company")

    # salary
    if profile.min_salary_eur is not None and job["salary_max"] is not None and job["salary_max"] < profile.min_salary_eur:
        reasons.append("salary_below_min")

    return reasons


def post_blockers(a: object, profile: Profile) -> list[str]:
    """LLM-assessment-based blockers. `a` is an llm.assess.Assessment."""
    reasons: list[str] = []
    if getattr(a, "is_staffing_agency", False) and profile.block_zeitarbeit:
        reasons.append("zeitarbeit")
    seniority = getattr(a, "seniority", "unknown")
    if seniority != "unknown" and seniority not in profile.seniority:
        reasons.append(f"seniority:{seniority}")

    german_required = getattr(a, "german_level_required", "unknown")
    if german_required != "unknown" and LANG_ORDER.get(german_required, 0) > LANG_ORDER.get(profile.languages.german, 0):
        reasons.append("german_level")
    english_required = getattr(a, "english_level_required", "unknown")
    if english_required != "unknown" and LANG_ORDER.get(english_required, 0) > LANG_ORDER.get(profile.languages.english, 0):
        reasons.append("english_level")

    if profile.remote == "remote_only" and getattr(a, "remote", "unknown") == "onsite":
        reasons.append("not_remote")

    if profile.min_salary_eur is not None:
        salary_max = getattr(a, "salary_max_eur", None)
        if salary_max is not None and salary_max < profile.min_salary_eur:
            reasons.append("salary_below_min")
    return reasons