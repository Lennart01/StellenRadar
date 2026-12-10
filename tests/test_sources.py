import json
from pathlib import Path

import httpx
import respx

from stellenradar.config import ArbeitsagenturCfg, GreenhouseCfg, LeverCfg, PersonioCfg
from stellenradar.profile import Profile
from stellenradar.sources import make_http_client
from stellenradar.sources.arbeitsagentur import SEARCH_URL, ArbeitsagenturSource
from stellenradar.sources.greenhouse import GreenhouseSource
from stellenradar.sources.lever import LeverSource
from stellenradar.sources.personio import PersonioSource

FIXTURES = Path(__file__).parent / "fixtures"
PROFILE = Profile(
    target_titles=["Softwareentwickler"],
    locations=[{"wo": "München", "umkreis_km": 50}],
)


def _load(name):
    return (FIXTURES / name).read_text()


@respx.mock
def test_arbeitsagentur_maps_items():
    respx.get(SEARCH_URL).mock(
        return_value=httpx.Response(200, json=json.loads(_load("ba_search.json")))
    )
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg())
    postings = list(src.fetch(PROFILE))
    assert postings
    for p in postings:
        assert p.title and p.company and p.url and p.source_id
        assert p.source == "arbeitsagentur"


@respx.mock
def test_arbeitsagentur_stops_when_ergebnisliste_missing():
    # page 1 returns results, page 2 omits ergebnisliste entirely
    first = json.loads(_load("ba_search.json"))
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=first)
        return httpx.Response(200, json={"maxErgebnisse": 9999})

    respx.get(SEARCH_URL).mock(side_effect=handler)
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg(max_pages=10, page_size=5))
    postings = list(src.fetch(PROFILE))
    assert calls["n"] == 2
    assert postings


def test_greenhouse_maps_and_drops_madrid():
    data = json.loads(_load("greenhouse_n26.json"))
    with respx.mock:
        respx.get(url__startswith="https://boards-api.greenhouse.io").mock(
            return_value=httpx.Response(200, json=data)
        )
        src = GreenhouseSource(make_http_client(), GreenhouseCfg(boards=["n26"]))
        postings = list(src.fetch(PROFILE))
    assert postings
    for p in postings:
        assert p.title and p.company and p.url and p.source_id
        # pure Madrid postings are dropped; mixed locations like
        # "Barcelona, Berlin or Madrid" stay (they contain a German city)
        assert p.location_raw.strip().casefold() != "madrid"


def test_lever_maps():
    # leverdemo has no German locations, so the Germany filter drops everything
    # when fetching through the filter; verify mapping via _map_posting directly.
    data = json.loads(_load("lever_leverdemo.json"))
    src = LeverSource(make_http_client(), LeverCfg(companies=["leverdemo"]))
    postings = [src._map_posting(item, "leverdemo") for item in data]
    postings = [p for p in postings if p is not None]
    assert postings
    for p in postings:
        assert p.title and p.company and p.url and p.source_id
    # through fetch(), the Germany filter drops all leverdemo postings
    with respx.mock:
        respx.get(url__startswith="https://api.lever.co").mock(
            return_value=httpx.Response(200, json=data)
        )
        assert list(src.fetch(PROFILE)) == []


def test_personio_maps():
    xml = _load("personio_personio.xml")
    with respx.mock:
        respx.get(url__startswith="https://personio.jobs.personio.de").mock(
            return_value=httpx.Response(200, text=xml)
        )
        src = PersonioSource(make_http_client(), PersonioCfg(companies=["personio"]))
        postings = list(src.fetch(PROFILE))
    assert postings
    for p in postings:
        assert p.title and p.company and p.source_id


@respx.mock
def test_arbeitsagentur_no_window_sends_no_date_param():
    # veroeffentlicht_seit_days=None (default): no veroeffentlichtseit param,
    # all fixture items yielded regardless of datumErsteVeroeffentlichung
    seen_params = []

    def handler(request):
        seen_params.append(dict(request.url.params))
        return httpx.Response(200, json=json.loads(_load("ba_search.json")))

    respx.get(SEARCH_URL).mock(side_effect=handler)
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg())
    postings = list(src.fetch(PROFILE))
    assert len(postings) == 5  # fixture has 5 items, incl. 2025-07-13
    assert all("veroeffentlichtseit" not in p for p in seen_params)
    assert src.report.fetched == 10  # fixture served twice: page 1 full, page 2 repeats it
    assert src.report.yielded == 5
    assert src.report.errors == []


@respx.mock
def test_arbeitsagentur_window_sends_param():
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json={"ergebnisliste": []}))
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg(veroeffentlicht_seit_days=14))
    list(src.fetch(PROFILE))
    # one title x one location -> one request
    assert respx.calls.call_count >= 1
    assert "veroeffentlichtseit=14" in str(respx.calls[0].request.url)


@respx.mock
def test_arbeitsagentur_page1_error_recorded_not_raised(monkeypatch):
    from stellenradar.sources import base

    monkeypatch.setattr(base.time, "sleep", lambda *_: None)
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(500))
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg())
    postings = list(src.fetch(PROFILE))
    assert postings == []
    assert src.report.errors  # run accounting surfaces the failure


@respx.mock
def test_arbeitsagentur_429_then_success(monkeypatch):
    from stellenradar.sources import base

    monkeypatch.setattr(base.time, "sleep", lambda *_: None)
    first = json.loads(_load("ba_search.json"))
    responses = [httpx.Response(429), httpx.Response(200, json=first)]

    def handler(request):
        return responses.pop(0) if responses else httpx.Response(200, json={"ergebnisliste": []})

    respx.get(SEARCH_URL).mock(side_effect=handler)
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg())
    postings = list(src.fetch(PROFILE))
    assert len(postings) == 5


def test_is_germany_rules():
    from stellenradar.sources.base import is_germany

    profile = Profile(locations=[{"wo": "Tübingen", "umkreis_km": 25}])
    assert is_germany("Remote - US", profile) is False
    assert is_germany("Remote", profile) is True
    assert is_germany("Tübingen", profile) is True  # normalized match against search wo
    assert is_germany("Messenger Team", profile) is False  # no substring city match
    assert is_germany("Berlin, Germany", profile) is True
    assert is_germany("Karlsruhe or Stuttgart", profile) is True
    assert is_germany("Madrid, Spain", profile) is False