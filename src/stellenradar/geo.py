"""Location model: German gazetteer lookups and the profile search area.

The gazetteer (defaults/geo_de.tsv.gz) is built from the GeoNames DE postal-code
dump (CC BY 4.0) by scripts/build_geo_de.py: one row per place name (norm_city key,
same-name places more than 25 km apart are separate rows) and one per PLZ.

One rule for every source: a job is inside the search area when one of its places
lies within the radius of a profile location, or when it is remote. A location that
cannot be resolved is *unknown* and is never dropped or blocked.
"""

from __future__ import annotations

import gzip
import math
import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from .normalize import norm_city

if TYPE_CHECKING:
    from .profile import Profile

GEO_FILE = Path(__file__).parent / "defaults" / "geo_de.tsv.gz"

Point = tuple[float, float]

_TRANSLIT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_PLZ = re.compile(r"(?<!\d)(\d{5})(?!\d)")
_SPLIT = re.compile(r"[,;/|•]|\s+-\s+|\s+(?:or|oder|und|and|&)\s+", re.IGNORECASE)
_MORE = re.compile(r"\+\s*-?\d+\s*(?:weitere|more|other)\b.*$", re.IGNORECASE)
_NOISE_PREFIX = re.compile(
    r"^(?:greater|metropolregion|großraum|grossraum|raum|region|landkreis|kreis|kr\.?|stadt|d-)\s+",
    re.IGNORECASE,
)
_NOISE_SUFFIX = re.compile(
    r"\s+(?:metropolitan area|metro area|area|region|und umgebung|umgebung|\(stadt\)|stadt)$",
    re.IGNORECASE,
)
_GERMANY = re.compile(r"\b(?:germany|deutschland|deutschlandweit|bundesweit|de)\b")
_REMOTE = re.compile(
    r"\b(?:remote|home ?office|homeoffice|mobiles arbeiten|work from home|anywhere|emea|europe|europa|dach)\b"
)
_HYBRID = re.compile(r"\bhybrid\b")
# English state names and other qualifiers that must not resolve as a village of the same name
_STATE_WORDS = frozenset(
    {
        "bavaria", "hesse", "lower saxony", "north rhine-westphalia", "rhineland-palatinate",
        "thuringia", "saxony", "saxony-anhalt", "mecklenburg-western pomerania",
        "mecklenburg-vorpommern", "schleswig-holstein", "saarland",
        "baden-wuerttemberg", "baden-wurttemberg", "baden wuerttemberg", "bayern", "hessen",
        "niedersachsen", "nordrhein-westfalen", "nrw", "rheinland-pfalz", "sachsen",
        "sachsen-anhalt", "thueringen", "bw",
    }
)
_FOREIGN = re.compile(
    r"\b(?:austria|oesterreich|switzerland|schweiz|suisse|usa|us|united states|united kingdom|uk|"
    r"england|ireland|irland|poland|polen|netherlands|niederlande|nederland|belgium|belgien|"
    r"france|frankreich|spain|spanien|italy|italien|portugal|czechia|czech republic|tschechien|"
    r"denmark|daenemark|sweden|schweden|norway|norwegen|finland|finnland|luxembourg|luxemburg|"
    r"canada|india|indien|romania|rumaenien|hungary|ungarn|croatia|kroatien|"
    r"wien|vienna|zuerich|zurich|basel|bern|genf|geneva|salzburg|graz|innsbruck|amsterdam|"
    r"rotterdam|london|paris|warsaw|warschau|krakow|prag|prague|kopenhagen|copenhagen|stockholm|"
    r"madrid|barcelona|lisbon|lissabon|dublin|milan|mailand|brussels|bruessel|new york|"
    r"san francisco)\b"
)


@cache
def _gazetteer() -> dict[str, tuple[Point, ...]]:
    table: dict[str, list[Point]] = {}
    with gzip.open(GEO_FILE, "rt", encoding="utf-8") as fh:
        for line in fh:
            key, lat, lon = line.rstrip("\n").split("\t")
            table.setdefault(key, []).append((float(lat), float(lon)))
    return {k: tuple(v) for k, v in table.items()}


def haversine_km(a: Point, b: Point) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def _flat(text: str) -> str:
    return text.casefold().translate(_TRANSLIT)


def _lookup(part: str) -> tuple[Point, ...]:
    """Places of one location fragment (PLZ first, then the name and its fallbacks)."""
    table = _gazetteer()
    m = _PLZ.search(part)
    if m and m.group(1) in table:
        return table[m.group(1)]
    name = _PLZ.sub(" ", part).strip()
    name = _NOISE_PREFIX.sub("", name).strip()
    name = _NOISE_SUFFIX.sub("", name).strip()
    candidates = [name]
    if re.search(r"\s+bei\s+", name, re.IGNORECASE):
        candidates.append(re.split(r"\s+bei\s+", name, flags=re.IGNORECASE)[0])
    if "(" in name:
        candidates.append(re.sub(r"\s*\([^)]*\)\s*$", "", name))  # "Reichelsheim (Odenwald)"
    if "-" in name:
        candidates.append(name.split("-")[0])  # district suffix: "Stuttgart-Vaihingen"
    for cand in candidates:
        key = norm_city(cand)
        if key and key in table:
            return table[key]
    return ()


@dataclass
class Located:
    """What a location string says about where a job is."""

    points: list[Point] = field(default_factory=list)
    names: set[str] = field(default_factory=set)  # norm_city of every place fragment
    unresolved: bool = False  # a place-like fragment that the gazetteer does not know
    remote: bool = False  # a remote/home-office word (hybrid does not count)
    germany: bool = False  # a Germany-wide word without a resolvable place
    foreign: bool = False


def locate(location: str) -> Located:
    out = Located()
    text = _MORE.sub("", location or "").strip()
    if not text:
        return out
    flat = _flat(text)
    out.remote = bool(_REMOTE.search(flat))
    for raw in _SPLIT.split(text):
        part = raw.strip()
        if part.startswith("(") and part.endswith(")"):
            part = part[1:-1].strip()
        if not part:
            continue
        pflat = _flat(part)
        if _REMOTE.search(pflat) or _HYBRID.search(pflat) or _GERMANY.fullmatch(pflat):
            continue
        if pflat in _STATE_WORDS or _FOREIGN.fullmatch(pflat):
            continue
        points = _lookup(part)
        if points:
            out.points.extend(points)
            out.names.add(norm_city(part))
        else:
            out.unresolved = True
            out.names.add(norm_city(part))
    if not out.points:
        out.foreign = bool(_FOREIGN.search(flat)) and not _GERMANY.search(flat)
        out.germany = bool(_GERMANY.search(flat))
    return out


@dataclass(frozen=True)
class _Center:
    label: str
    key: str
    points: tuple[Point, ...]
    radius_km: int


class SearchArea:
    """The profile's locations with radius; `contains` is the one location rule."""

    def __init__(self, centers: list[_Center]) -> None:
        self._centers = centers
        self.unresolved = [c.label for c in centers if not c.points]

    @classmethod
    def from_profile(cls, profile: Profile) -> SearchArea:
        centers: list[_Center] = []
        seen: set[str] = set()
        for loc in profile.locations:
            key = norm_city(loc.wo)
            if not key or key in seen:
                continue
            seen.add(key)
            centers.append(_Center(loc.wo, key, _lookup(loc.wo), loc.umkreis_km))
        return cls(centers)

    def warnings(self) -> list[str]:
        return [
            f"profile location '{wo}' is not in the gazetteer: jobs match it only by exact city name"
            for wo in self.unresolved
        ]

    def contains(self, location: str, remote: bool | None = None, *, strict: bool = False) -> bool | None:
        """True: inside the area (or a remote job in Germany). False: outside or abroad.

        None: unknown (no resolvable place, a remote word, or an unresolved fragment
        next to places outside the area). None never drops or blocks a job.
        `strict` is for global boards (ATS): an unknown place without a Germany or
        remote word ("Toronto, Ontario") is False there, since most of their postings
        are abroad.
        """
        loc = locate(location)
        if not loc.points and (loc.foreign or (strict and not (loc.germany or loc.remote))):
            return False  # "Remote - US" is remote, but not from Germany
        if remote is True:
            return True
        for center in self._centers:
            if center.points:
                if any(
                    haversine_km(cp, jp) <= center.radius_km for cp in center.points for jp in loc.points
                ):
                    return True
            elif center.key in loc.names:
                return True
        if loc.points:
            if loc.remote or loc.unresolved or not self._centers:
                return None
            return False
        return None
