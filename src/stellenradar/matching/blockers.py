"""Hard blockers: rules applied before the LLM sees a job."""

from __future__ import annotations

import re
import sqlite3

from ..geo import SearchArea
from ..models import MIN_DESCRIPTION_CHARS
from ..normalize import norm_company, norm_title
from ..profile import Profile

# Staffing agencies across all fields. Users add more through profile.exclude_companies.
STAFFING_AGENCIES = (
    "randstad", "adecco", "manpower", "persona service", "orizon", "hays", "gulp",
    "amadeus fire", "brunel", "dis ag", "tempton", "arwa", "piening", "timepartner",
    "academic work", "experis", "akkodis", "modis", "ferchau", "bindan", "jobactive",
    "start people", "dekra arbeit", "trenkwalder", "i.k. hofmann", "hofmann personal",
    "zag personal", "gi group", "tempo-team", "office people", "jobs in time", "avanti personal",
    "unique personalservice", "actief", "franz & wach",
)

# both stems: the service (Personaldienstleistung/en) AND the provider (Personaldienstleister),
# the term staffing ads actually use for themselves; \w* covers the compounds/inflections of both.
# "für unseren Kunden" (accusative singular: for our client) is staffing wording; the plural
# "für unsere Kunden" (for our customers) is how every service company describes its work.
_ZEITARBEIT_DESC = re.compile(
    r"(?i)\b(arbeitnehmerüberlassung|zeitarbeit\w*|personaldienstleistung\w*|personaldienstleister\w*"
    r"|im auftrag unseres kunden|für unseren kunden\b)"
)

# Managerial units whose -leiter/-leitung is a lead role. Other compounds (Projekt-, Bau-,
# Filial-, Schichtleiter …) are ordinary job titles in many fields; the LLM judges those.
_LEAD_UNITS = (
    r"team|abteilungs?|bereichs?|gruppen?|fachgruppen?|referats?|amts?|fachbereichs?|sachgebiets?"
    r"|dienststellen?|standort|niederlassungs?|geschäftsbereichs?|geschaeftsbereichs?"
    r"|betriebs?|pflegedienst|kita|schul"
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
            r"\blead\b|\bteamlead\w*|\bprincipal\b|\bhead of\b|\bleiter(in|innen)?\b|\bleitung\b"
            rf"|\b(?:{_LEAD_UNITS})(?:leiter\w*|leitung\w*)"
        )),
    ("senior", re.compile(r"\bsenior\b|\bseniorin\b|\bsr\b(?!\.)|\berfahr\w*\b")),
    ("junior", re.compile(r"\bjunior\b|\bjuniorin\b|\bjr\b|\beinsteiger\b|\bgraduate\b|\btrainee\b|\babsolvent(in)?\b")),
]

LANG_ORDER = {"none": 0, "A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}


def _col(job: sqlite3.Row, key: str) -> object:
    """A column of the job row, None when the query did not select it."""
    try:
        return job[key]
    except (IndexError, KeyError):
        return None


def _asked_for(title_norm: str, classes: set[str], profile: Profile) -> bool:
    """The job title contains a target title that carries the same seniority signal.

    "Teamleiter Logistik" as a target title means the user wants that lead role even
    with seniority [mid, senior]; a plain "Python Entwickler" target does not exempt
    "Werkstudent Python Entwickler".
    """
    for t in profile.target_titles:
        nt = norm_title(re.sub(r"\s*\([^)]*\)", "", t))
        if nt and nt in title_norm and classes & _classify_seniority(nt)[0]:
            return True
    return False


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


def pre_blockers(job: sqlite3.Row, profile: Profile, area: SearchArea | None = None) -> list[str]:
    """Blockers computable without the LLM. Each returns a reason string.

    `area` is the profile's search area (built from the profile when None); the job
    location comes from the `locations_raw` column (rescore selects it) or `city`.
    """
    reasons: list[str] = []
    title_norm = job["title_norm"]
    company_norm = job["company_norm"]
    description = job["description"] or ""

    # zeitarbeit
    if profile.block_zeitarbeit and (
        _AGENCY_RE.search((job["company"] or "").casefold()) or _ZEITARBEIT_DESC.search(description)
    ):
        reasons.append("zeitarbeit")

    # seniority (a title that contains one of the user's target titles is what they asked for)
    classes, matched = _classify_seniority(title_norm)
    if matched and not (classes & set(profile.seniority)) and not _asked_for(title_norm, classes, profile):
        reasons.append(f"seniority:{min(classes)}")

    # search area (one rule for every source; an unknown location never blocks)
    remote = _col(job, "remote")
    location = str(_col(job, "locations_raw") or _col(job, "city") or "")
    if location or remote == 1:
        area = area or SearchArea.from_profile(profile)
        if area.contains(location, True if remote == 1 else None) is False:
            reasons.append("outside_area")

    # remote_only: the posting itself says there is no home office
    if profile.remote == "remote_only" and remote == 0:
        reasons.append("not_remote")

    # must_have (only with a description long enough to be assessed at all)
    if len(description) >= MIN_DESCRIPTION_CHARS:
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