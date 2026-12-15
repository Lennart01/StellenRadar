import pytest

from stellenradar.geo import SearchArea, locate
from stellenradar.profile import Profile

KARLSRUHE = SearchArea.from_profile(Profile(locations=[{"wo": "Karlsruhe", "umkreis_km": 50}]))


@pytest.mark.parametrize(
    "location",
    [
        "Freiburg im Breisgau",
        "Bautzen",
        "Bielefeld",
        "Darmstadt",
        "Saarbrücken",
        "Offenbach am Main",
        "Oldenburg (Oldb)",
        "Münster (Westf.)",
        "Frankfurt (Oder)",
        "Halle (Saale)",
        "Coblenz, Rhineland-Palatinate, Germany",
        "Greater Munich Metropolitan Area",
        "Poing bei München",
        "Taufkirchen, Kreis München",
        "Stuttgart-Vaihingen",
        "76131 Karlsruhe",
    ],
)
def test_german_places_resolve(location):
    # the old fixed city list missed every one of these (or kept a typo of them)
    assert locate(location).points, location


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("Ettlingen", True),  # ~8 km
        ("Bruchsal", True),
        ("76131 Karlsruhe", True),  # a PLZ wins over the name
        ("Karlsruhe, Baden-Württemberg, Germany", True),  # state/country fragments are noise
        ("Stuttgart Region", False),  # noise word stripped; Stuttgart is ~62 km away
        ("Hamburg", False),
        ("Berlin, Hamburg", False),
        ("Reichelsheim (Odenwald)", False),  # landscape qualifier stripped as a fallback
        ("Telgte (bei Münster)", False),
        ("Berlin, Bruchsal", True),  # one place inside is enough
        ("Remote - US", False),  # remote, but not from Germany
        ("Vienna, Austria", False),
        ("Deutschlandweit", None),
        ("Bundesweit", None),
        ("Remote - EMEA", None),
        ("Hybrid", None),
        ("Homeoffice", None),
        ("Berlin, Remote", None),  # remote word: the LLM judges
        ("Hamburg, Altona-Unbekannt", None),  # an unresolved fragment next to an outside place
        ("", None),
    ],
)
def test_contains(location, expected):
    assert KARLSRUHE.contains(location) is expected


def test_remote_job_is_inside_unless_abroad():
    assert KARLSRUHE.contains("Hamburg", remote=True) is True
    assert KARLSRUHE.contains("Remote - US", remote=True) is False


def test_strict_mode_needs_a_germany_or_remote_word_for_unknown_places():
    # global ATS boards: a place the gazetteer does not know is abroad unless it says otherwise
    assert KARLSRUHE.contains("Toronto, Ontario", strict=True) is False
    assert KARLSRUHE.contains("Toronto, Ontario") is None
    assert KARLSRUHE.contains("Remote", strict=True) is None
    assert KARLSRUHE.contains("Germany", strict=True) is None


def test_ambiguous_name_uses_the_nearest_place():
    # several German towns are called Neustadt; one lies within 50 km of Karlsruhe
    assert len(locate("Neustadt").points) > 1
    assert KARLSRUHE.contains("Neustadt") is True


def test_unresolved_profile_location_falls_back_to_exact_match_and_warns():
    area = SearchArea.from_profile(Profile(locations=[{"wo": "Atlantis", "umkreis_km": 50}]))
    assert area.unresolved == ["Atlantis"]
    assert "Atlantis" in area.warnings()[0]
    assert area.contains("Atlantis") is True
    assert area.contains("Hamburg") is False


def test_no_profile_locations_keeps_german_places():
    area = SearchArea.from_profile(Profile(remote="remote_only"))
    assert area.contains("Hamburg") is None
    assert area.contains("Madrid, Spain") is False
