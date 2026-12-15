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

# both stems: the service (Personaldienstleistung/en) AND the provider (Personaldienstleister),
# the term staffing ads actually use for themselves; \w* covers the compounds/inflections of both.
_ZEITARBEIT_DESC = re.compile(
    r"(?i)\b(arbeitnehmerüberlassung|zeitarbeit\w*|personaldienstleistung\w*|personaldienstleister\w*|im auftrag unseres kunden|für unsere(?:e)?n? kunde[n]?\b|für unsere kunde[n]?\b)"
)

# seniority classification, in this order; first match wins.
# Every alternative is word-bounded: unanchored substrings false-blocked real titles
# ("synthesis" matched thesis, "head office" matched head of, "tourleiter" matched leiter).
_SENIORITY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("student", re.compile(
            r"\bwerkstudent(en)?\b|\bpraktikum\b|\bpraktikant(in)?\b|\bintern\b|\binternship\b"
            r"|\bausbildung\b|\bazubi\b|\bduales studium\b|\babschlussarbeit\b|\bthesis\b"
            r"|\bbachelorand\b|\bmasterand\b|\bstudent(en)?\b|\bstudents\b"
        )),
    ("lead", re.compile(
            r"\blead\b|\bprincipal\b|\bstaff\b|\bhead of\b|\bleiter\b|\bleiter(in)?\b"
            r"|\b(?!(?:ein|ab|an|um|zu|weiter|rohr|strom|über|ueber|wasser|gas|fern|durch)leitung\b)\w*leitung\b"
            # compounds: teamleiter, projektleiter, abteilungsleiter, … (word-bounded lead words
            # missed them; "tourleiter" stays out via the lookahead). \w* covers the inflections
            # (teamleiterin, teamleiterin(nen)); the lookahead anchors at the word end.
            r"|\b(?!(?:tour|fern|sehe|berg|bach|tal|dorf|sturz)leiter\w*)\w*leiter\w*"
        )),
    ("senior", re.compile(r"\bsenior\b|\bseniorin\b|\bsr\b(?!\.)|\berfahr\w*\b")),
    ("junior", re.compile(r"\bjunior\b|\bjuniorin\b|\bjr\b|\beinsteiger\b|\bgraduate\b|\btrainee\b|\babsolvent(in)?\b")),
]

LANG_ORDER = {"none": 0, "A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}


_AGENCY_RE = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(a) for a in STAFFING_AGENCIES) + r")(?!\w)")


def _term_pattern(term: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w])" + re.escape(term.casefold()) + r"(?![\w])", re.IGNORECASE)


def _in_parens(s: str, start: int, end: int) -> bool:
    """True when s[start:end] sits inside an enclosing (...) pair."""
    open_ = s.rfind("(", 0, start)
    close_before = s.rfind(")", 0, start)
    close = s.find(")", end)
    open_after = s.find("(", end)
    return open_ > close_before and close != -1 and (open_after == -1 or close < open_after)


def _classify_seniority(title_norm: str) -> tuple[set[str], bool]:
    """Return (class set, matched). Parenthesized match -> {mid, cls}."""
    for cls, pattern in _SENIORITY_PATTERNS:
        m = pattern.search(title_norm)
        if not m:
            continue
        start, end = m.span()
        if _in_parens(title_norm, start, end):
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
        _AGENCY_RE.search((job["company"] or "").casefold()) or _ZEITARBEIT_DESC.search(description)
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

    # excluded titles (word-bounded: "test" must not block "latest cloud engineer")
    for kw in profile.exclude_title_keywords:
        if _term_pattern(kw).search(title_norm):
            reasons.append(f"excluded_title:{kw}")

    # excluded companies
    if any(norm_company(x) == company_norm for x in profile.exclude_companies):
        reasons.append("excluded_company")

    # salary: block only when the CEILING is known and below the minimum. A known floor
    # below the minimum does not prove the job pays below it (open-ended tops are common),
    # so salary_min alone never blocks.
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

    # remote_only means no office days: onsite AND hybrid both violate it
    if profile.remote == "remote_only" and getattr(a, "remote", "unknown") in ("onsite", "hybrid"):
        reasons.append("not_remote")

    if profile.min_salary_eur is not None:
        salary_max = getattr(a, "salary_max_eur", None)
        if salary_max is not None and salary_max < profile.min_salary_eur:
            reasons.append("salary_below_min")
    return reasons