from stellenradar.profile import Profile, effective_searches


def _profile(**kw):
    defaults = {
        "target_titles": [
            "Cloud Platform Engineer",
            "Site Reliability Engineer (SRE)",
            "DevOps Engineer",
        ],
        "locations": [{"wo": "Karlsruhe", "umkreis_km": 25}],
    }
    defaults.update(kw)
    return Profile(**defaults)


def test_titles_expanded_per_location():
    searches = effective_searches(_profile())
    was_list = [s.was for s in searches]
    assert was_list[0] == "Cloud Platform Engineer"
    # parenthetical removed, SRE kept as its own title
    assert "Site Reliability Engineer" in was_list
    assert "SRE" in was_list
    assert "Site Reliability Engineer (SRE)" not in was_list
    for s in searches:
        assert s.wo == "Karlsruhe"
        assert s.umkreis_km == 25


def test_max_titles_caps():
    searches = effective_searches(_profile(), max_titles=2)
    was_list = [s.was for s in searches]
    assert was_list == ["Cloud Platform Engineer", "Site Reliability Engineer"]


def test_no_locations_yields_nothing():
    assert effective_searches(_profile(locations=[])) == []


def test_no_titles_yields_nothing():
    assert effective_searches(_profile(target_titles=[])) == []


def test_multiple_locations_combined_with_all_titles():
    profile = _profile(
        locations=[
            {"wo": "Karlsruhe", "umkreis_km": 25},
            {"wo": "Stuttgart", "umkreis_km": 50},
            {"wo": "karlsruhe", "umkreis_km": 99},
        ]
    )
    searches = effective_searches(profile)
    karlsruhe = [s for s in searches if s.wo == "Karlsruhe"]
    stuttgart = [s for s in searches if s.wo == "Stuttgart"]
    assert len(karlsruhe) == len(stuttgart) == 4
    assert {s.umkreis_km for s in karlsruhe} == {25}  # first spelling/radius wins
    assert {s.umkreis_km for s in stuttgart} == {50}
    assert len(searches) == 8


def test_case_insensitive_title_dedup():
    profile = _profile(target_titles=["cloud platform engineer", "Cloud Platform Engineer"])
    assert len(effective_searches(profile)) == 1