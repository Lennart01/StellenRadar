import pytest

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


def test_max_titles_caps_target_titles_not_their_abbreviations():
    # the "(SRE)" abbreviation is searched too, without using up a slot of the cap
    searches = effective_searches(_profile(), max_titles=2)
    was_list = [s.was for s in searches]
    assert was_list == ["Cloud Platform Engineer", "Site Reliability Engineer", "SRE"]


def test_remote_only_adds_germany_wide_remote_queries_and_needs_no_location():
    profile = _profile(remote="remote_only", locations=[])
    searches = effective_searches(profile, max_titles=1)
    assert [(s.was, s.wo, s.umkreis_km, s.remote) for s in searches] == [
        ("Cloud Platform Engineer", "", None, True)
    ]
    with_location = effective_searches(_profile(remote="remote_only"), max_titles=1)
    assert [(s.wo, s.remote) for s in with_location] == [("Karlsruhe", False), ("", True)]


def test_unknown_profile_key_is_an_error():
    # a renamed or misspelt key ("searches:", "location:") must not be ignored silently
    with pytest.raises(ValueError, match="searches"):
        Profile.model_validate({"target_titles": ["X"], "searches": [{"was": "X", "wo": "Berlin"}]})


def test_radius_is_bounded():
    with pytest.raises(ValueError):
        Profile.model_validate({"locations": [{"wo": "Berlin", "umkreis_km": 201}]})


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


def test_packaged_defaults_are_profession_agnostic():
    # The bundled profile must not carry search terms or locations: a fresh install
    # must not silently crawl someone else's (or the maintainer's) job market.
    import yaml

    from stellenradar.config import DEFAULTS_DIR

    profile = Profile.model_validate(yaml.safe_load((DEFAULTS_DIR / "profile.yaml").read_text()))
    assert profile.target_titles == []
    assert profile.locations == []
    cfg = yaml.safe_load((DEFAULTS_DIR / "config.yaml").read_text())
    # the regional (BW-only) source is opt-in
    assert cfg["sources"]["karriere_bw"]["enabled"] is False


def test_unknown_config_key_is_an_error():
    from pydantic import ValidationError

    from stellenradar.config import AppConfig

    # renamed keys (max_title_queries -> max_titles, stellenanzeigen.cities removed) fail loudly
    with pytest.raises(ValidationError, match="max_title_queries"):
        AppConfig.model_validate({"sources": {"linkedin": {"max_title_queries": 3}}})
    with pytest.raises(ValidationError, match="cities"):
        AppConfig.model_validate({"sources": {"stellenanzeigen": {"cities": ["Berlin"]}}})


def test_config_validation_rejects_bad_values():
    from pydantic import ValidationError

    from stellenradar.config import AppConfig

    # out-of-range notify threshold
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"notify": {"min_score": 150}})
    # non-positive LLM concurrency
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"llm": {"concurrency": 0}})
    # empty jobspy sites (jobspy raises on an empty site_name list)
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"sources": {"jobspy": {"sites": []}}})
    # non-positive arbeitsagentur page_size / max_pages
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"sources": {"arbeitsagentur": {"page_size": 0}}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"sources": {"arbeitsagentur": {"max_pages": 0}}})
    # non-positive ghost windows
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"ghost": {"gone_after_days": 0}})


def test_max_limit_semantics():
    from stellenradar.config import AppConfig
    from stellenradar.llm.assess import max_limit

    cfg = AppConfig()
    cfg.llm.batch_max_jobs = None
    # no caller cap and no configured bound -> unlimited
    assert max_limit(0, cfg) is None
    assert max_limit(None, cfg) is None
    # caller cap only
    assert max_limit(10, cfg) == 10
    # configured bound only: a None caller limit must NOT mean unlimited
    cfg.llm.batch_max_jobs = 25
    assert max_limit(0, cfg) == 25
    assert max_limit(None, cfg) == 25
    # tighter of the two wins
    assert max_limit(10, cfg) == 10
