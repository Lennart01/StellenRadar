"""Text normalization and fingerprinting for dedup."""

from __future__ import annotations

import hashlib
import re
from datetime import date

from markdownify import markdownify as _markdownify

# --- title -----------------------------------------------------------------

_GENDER_PAREN = re.compile(r"\(\s*[mwfdxi]\s*(/\s*[mwfdxi]\s*){1,3}\)")
_GENDER_WORD = re.compile(r"\(\s*(all genders|alle geschlechter|gn\*?|m/w/d)\s*\)")
_GENDER_BARE = re.compile(r"\b(m/w/d|w/m/d|m/f/d|d/f/m|f/m/d)\b", re.IGNORECASE)
_IN_SUFFIX = re.compile(r"(\*in|:in|/-in)\s*$")
_DASHES = re.compile(r"[-/–,]")


def norm_title(s: str) -> str:
    s = s.casefold()
    s = _GENDER_PAREN.sub(" ", s)
    s = _GENDER_WORD.sub(" ", s)
    s = _GENDER_BARE.sub(" ", s)
    s = re.sub(r"(\*in|:in|/-in)\b", " ", s)
    s = _DASHES.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


# --- company ---------------------------------------------------------------

_LEGAL_FORMS = (
    "gmbh & co. kg",
    "gmbh & co kg",
    "ug (haftungsbeschränkt)",
    "gmbh",
    "mbh",
    "ag",
    "se",
    "kg",
    "kgaa",
    "ohg",
    "gbr",
    "e.v.",
    "e.v",
    "ug",
    "inc.",
    "inc",
    "ltd.",
    "ltd",
    "llc",
    "plc",
    "b.v.",
    "b.v",
    "s.a.",
    "s.a",
)


def norm_company(s: str) -> str:
    s = re.sub(r"\s+", " ", s.casefold()).strip()
    # trailing punctuation ("Acme GmbH.", "Foo Ltd.") would block the legal-form
    # suffix match below; strip it first.
    s = s.rstrip(".")
    changed = True
    while changed and s:
        changed = False
        for form in _LEGAL_FORMS:
            if s == form:
                s = ""
                changed = True
                break
            if s.endswith(" " + form):
                s = s[: -(len(form) + 1)].rstrip()
                changed = True
                break
    return re.sub(r"[^\wäöüß&+ ]", "", s).strip()


# --- city ------------------------------------------------------------------

_TRANSLIT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_CITY_ALIASES = {
    "munich": "muenchen",
    "cologne": "koeln",
    "nuremberg": "nuernberg",
    "hanover": "hannover",
    "dusseldorf": "duesseldorf",
    "frankfurt am main": "frankfurt",
    "frankfurt a.m.": "frankfurt",
    "halle (saale)": "halle",
    "coblenz": "koblenz",
    "brunswick": "braunschweig",
}
# Parentheticals that name a state/region, not part of the city name
# ("Karlsruhe (Baden)", "München (Oberbayern)", "Oldenburg (Oldb)"). Qualifiers that
# distinguish a different city ("Frankfurt (Oder)") are NOT in this list and must survive.
# Entries are transliterated (ä -> ae, …): norm_city transliterates before the lookup.
_REGION_WORDS = frozenset(
    {
        "baden",
        "baden-wuerttemberg",
        "bayern",
        "oberbayern",
        "oberfranken",
        "unterfranken",
        "schwaben",
        "niederbayern",
        "oberpfalz",
        "brandenburg",
        "bremen",
        "hamburg",
        "hessen",
        "mecklenburg",
        "mecklenburg-vorpommern",
        "niedersachsen",
        "nordrhein-westfalen",
        "north rhine-westphalia",
        "pfalz",
        "rheinland-pfalz",
        "saarland",
        "sachsen",
        "sachsen-anhalt",
        "saxony",
        "saxony-anhalt",
        "schleswig",
        "schleswig-holstein",
        "thuringen",
        "thueringen",
        "wuerttemberg",
        "oldb",
        "oldb.",
        "westf",
        "westf.",
        "westfalen",
        "opf",
        "opf.",
        "ofr",
        "ofr.",
        "rhld",
        "rhld.",
        "rheinland",
        "holst",
        "holst.",
        "hess",
        "hess.",
    }
)
_REGION_PAREN = re.compile(r"\s*\(([^)]*)\)\s*$")


def norm_city(s: str) -> str:
    s = s.split(",")[0]
    s = s.casefold().translate(_TRANSLIT).strip()
    # strip a trailing region parenthetical ("karlsruhe (baden)" -> "karlsruhe"),
    # but keep city-distinguishing ones ("frankfurt (oder)").
    m = _REGION_PAREN.search(s)
    if m and m.group(1).strip() in _REGION_WORDS:
        s = s[: m.start()].strip()
    s = re.sub(r"\s+an der oder$", " (oder)", s)
    s = _CITY_ALIASES.get(s, s)
    s = re.sub(r"\s*\(saale\)\s*$", "", s)
    s = re.sub(r"\s+an der \w[\w\s-]*$", "", s)
    s = re.sub(r"\s+am main$", "", s)
    return re.sub(r"\s+", " ", s).strip()


# --- fingerprint -----------------------------------------------------------


def fingerprint(company_norm: str, title_norm: str, city_norm: str) -> str:
    joined = f"{company_norm}|{title_norm}|{city_norm}"
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()[:16]


# --- html -> markdown ------------------------------------------------------


def html_to_md(html_str: str) -> str:
    if not html_str:
        return ""
    # markdownify unescapes HTML entities itself; unescaping beforehand would
    # double-unescape (e.g. "&amp;lt;" would become a literal "<").
    return _markdownify(html_str, heading_style="ATX").strip()


def squeeze_blank_lines(text: str) -> str:
    """Collapse the runs of blank lines markdownify leaves into single blank lines."""
    return re.sub(r"(?:[ \t]*\n){3,}", "\n\n", text).strip()


def parse_date(value: str | None) -> date | None:
    """Parse an ISO-ish date string; None on anything unusable."""
    if not value:
        return None
    value = value.strip()[:10]
    try:
        # date.fromisoformat accepts "YYYY-MM-DD" and "YYYYMMDD"
        return date.fromisoformat(value)
    except ValueError:
        return None