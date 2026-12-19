import json
from pathlib import Path

import httpx
import respx

from stellenradar.config import (
    ArbeitsagenturCfg,
    GreenhouseCfg,
    KarriereBwCfg,
    LeverCfg,
    PersonioCfg,
    StellenanzeigenCfg,
    XingCfg,
)
from stellenradar.dedup import upsert_posting
from stellenradar.models import Posting, SourceKind
from stellenradar.profile import Profile
from stellenradar.sources import karriere_bw as karriere_bw_mod
from stellenradar.sources import make_http_client
from stellenradar.sources.arbeitsagentur import SEARCH_URL, ArbeitsagenturSource
from stellenradar.sources.base import query_key
from stellenradar.sources.greenhouse import GreenhouseSource
from stellenradar.sources.karriere_bw import KarriereBwSource
from stellenradar.sources.lever import LeverSource
from stellenradar.sources.personio import PersonioSource
from stellenradar.sources.stellenanzeigen import StellenanzeigenSource
from stellenradar.sources.xing import XingSource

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
def test_arbeitsagentur_complete_query_records_seen_refs():
    data = json.loads(_load("ba_search.json"))
    data["maxErgebnisse"] = len(data["ergebnisliste"])
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json=data))
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg(page_size=5))
    postings = list(src.fetch(PROFILE))
    assert len(postings) == 5
    assert len(src.report.queries) == 1
    cov = next(iter(src.report.queries.values()))
    assert cov.complete is True
    assert cov.seen == {item["referenznummer"] for item in data["ergebnisliste"]}
    assert src.report.truncated is False


@respx.mock
def test_arbeitsagentur_window_disables_absence_coverage():
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json={"ergebnisliste": []}))
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg(veroeffentlicht_seit_days=7))
    list(src.fetch(PROFILE))
    assert src.report.queries == {}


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


def test_greenhouse_keeps_the_search_area_and_drops_abroad():
    data = json.loads(_load("greenhouse_n26.json"))
    berlin = Profile(target_titles=["Engineer"], locations=[{"wo": "Berlin", "umkreis_km": 30}])
    with respx.mock:
        respx.get(url__startswith="https://boards-api.greenhouse.io").mock(
            return_value=httpx.Response(200, json=data)
        )
        src = GreenhouseSource(make_http_client(), GreenhouseCfg(boards=["n26"]))
        postings = list(src.fetch(berlin))
        # a München profile: Berlin is outside the area, the rest is abroad
        assert list(src.fetch(PROFILE)) == []
        assert any("outside the search area skipped" in w for w in src.report.warnings)
    assert postings
    for p in postings:
        assert p.title and p.company and p.url and p.source_id
        # Madrid/Barcelona/Paris postings are dropped; "Barcelona, Berlin or Madrid" stays
        assert "berlin" in p.location_raw.casefold()


@respx.mock
def test_greenhouse_board_error_only_invalidates_that_board():
    respx.get("https://boards-api.greenhouse.io/v1/boards/bad/jobs").mock(
        return_value=httpx.Response(500)
    )
    respx.get("https://boards-api.greenhouse.io/v1/boards/good/jobs").mock(
        return_value=httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 1,
                        "title": "Engineer",
                        "company_name": "Acme",
                        "absolute_url": "https://example.com/1",
                        "location": {"name": "München"},
                        "content": "",
                    }
                ]
            },
        )
    )
    src = GreenhouseSource(make_http_client(), GreenhouseCfg(boards=["bad", "good"]))
    postings = list(src.fetch(PROFILE))
    assert len(postings) == 1
    bad = src.report.queries[query_key({"board": "bad"})]
    good = src.report.queries[query_key({"board": "good"})]
    assert bad.complete is False and bad.seen == set()
    assert good.complete is True and good.seen == {"1"}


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
        cov = src.report.queries[query_key({"company": "leverdemo"})]
        assert cov.complete is True
        assert cov.seen == {str(item["id"]) for item in data if isinstance(item, dict) and item.get("id") is not None}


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
    cov = src.report.queries[query_key({"company": "personio"})]
    assert cov.complete is True
    assert {p.source_id for p in postings} <= cov.seen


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
    # the stop condition counts ACTUALLY fetched items against maxErgebnisse (192):
    # the fixture is served until max_pages (10) is exhausted, 5 items per page
    assert src.report.fetched == 50
    assert src.report.yielded == 5
    assert src.report.truncated  # 50 < 192: the crawl stopped before the end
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
    assert len(src.report.queries) == 1
    assert next(iter(src.report.queries.values())).complete is False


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


# --- karriere_bw -------------------------------------------------------------

# the fixtures list Tübingen, Karlsruhe, Freiburg and Ludwigsburg: all within 200 km of Stuttgart
KB_PROFILE = Profile(target_titles=["Referent"], locations=[{"wo": "Stuttgart", "umkreis_km": 200}])


@respx.mock
def test_karriere_bw_drops_postings_outside_the_search_area(monkeypatch):
    monkeypatch.setattr(karriere_bw_mod.time, "sleep", lambda *_: None)
    respx.get(karriere_bw_mod.API_URL).mock(
        return_value=httpx.Response(200, json=json.loads(_load("karriere_bw_page2.json")))
    )
    src = KarriereBwSource(make_http_client(), KarriereBwCfg())
    karlsruhe = Profile(target_titles=["Referent"], locations=[{"wo": "Karlsruhe", "umkreis_km": 30}])
    postings = list(src.fetch(karlsruhe))
    assert {p.city for p in postings} == {"Karlsruhe"}
    assert src.report.fetched == 5 and src.report.yielded == 2
    assert "karriere_bw: 3 postings outside the search area skipped" in src.report.warnings


@respx.mock
def test_karriere_bw_pages_until_has_next_false(monkeypatch):
    monkeypatch.setattr(karriere_bw_mod.time, "sleep", lambda *_: None)
    pages = {"1": json.loads(_load("karriere_bw_page1.json")), "2": json.loads(_load("karriere_bw_page2.json"))}
    respx.get(karriere_bw_mod.API_URL).mock(
        side_effect=lambda request: httpx.Response(200, json=pages[request.url.params["page"]])
    )
    src = KarriereBwSource(make_http_client(), KarriereBwCfg())
    postings = list(src.fetch(KB_PROFILE))
    expected = sum(len(p["listings"]) for p in pages.values())
    assert len(postings) == expected == 10
    for p in postings:
        assert p.title and p.company and p.url and p.source_id
        assert p.source == "karriere_bw" and p.source_kind == SourceKind.api
    first = postings[0]
    assert first.company == "Regierungspräsidium Tübingen"
    assert first.city == first.location_raw == "Tübingen"
    assert "Vergütung: E10" in first.description and "Bewerbungsfrist: 3. Januar 2027" in first.description
    assert src.report.errors == []
    assert src.report.fetched == src.report.yielded == 10
    assert len(respx.calls) == 2
    cov = src.report.queries[query_key({"stock": "all"})]
    assert cov.complete is True
    assert cov.seen == {p.source_id for p in postings}


@respx.mock
def test_karriere_bw_error_mid_crawl_is_recorded_as_partial(monkeypatch):
    monkeypatch.setattr(karriere_bw_mod.time, "sleep", lambda *_: None)
    page1 = json.loads(_load("karriere_bw_page1.json"))
    respx.get(karriere_bw_mod.API_URL).mock(
        side_effect=lambda request: httpx.Response(200, json=page1) if request.url.params["page"] == "1"
        else httpx.Response(500)
    )
    src = KarriereBwSource(make_http_client(), KarriereBwCfg())
    postings = list(src.fetch(KB_PROFILE))
    assert len(postings) == 5
    assert len(src.report.errors) == 1 and "page 2" in src.report.errors[0]
    assert src.report.queries[query_key({"stock": "all"})].complete is False


@respx.mock
def test_karriere_bw_max_pages_cap_is_a_truncated_crawl(monkeypatch):
    # an incomplete crawl must not look complete (absent postings would be marked gone),
    # and it is reported like every other paged source: truncated + a warning, not an error
    monkeypatch.setattr(karriere_bw_mod.time, "sleep", lambda *_: None)
    respx.get(karriere_bw_mod.API_URL).mock(
        return_value=httpx.Response(200, json=json.loads(_load("karriere_bw_page1.json")))
    )
    src = KarriereBwSource(make_http_client(), KarriereBwCfg(max_pages=2))
    list(src.fetch(KB_PROFILE))
    assert src.report.truncated is True
    assert src.report.errors == []
    assert any("max_pages=2" in w for w in src.report.warnings)


@respx.mock
def test_karriere_bw_enrich_replaces_summary_and_skips_stored(monkeypatch):
    monkeypatch.setattr(karriere_bw_mod.time, "sleep", lambda *_: None)
    respx.get(karriere_bw_mod.API_URL).mock(
        return_value=httpx.Response(200, json=json.loads(_load("karriere_bw_page2.json")))
    )
    detail = respx.get(url__startswith="https://karriere.baden-wuerttemberg.de/de/").mock(
        return_value=httpx.Response(200, text=_load("karriere_bw_detail.html"))
    )
    stored = {("karriere_bw", "3710")}
    src = KarriereBwSource(
        make_http_client(), KarriereBwCfg(), lambda source, sid: None if (source, sid) in stored else 0
    )
    postings = list(src.fetch(KB_PROFILE))
    src.enrich_descriptions(postings)
    by_id = {p.source_id: p for p in postings}
    assert detail.call_count == 4  # the stored posting is skipped
    assert "Aufgaben" in by_id["3709"].description and len(by_id["3709"].description) > 1000
    assert "Impressum" not in by_id["3709"].description  # only the <article> is used
    assert "Vergütung: " in by_id["3710"].description  # untouched listing summary


@respx.mock
def test_karriere_bw_enrich_failure_leaves_description_empty_for_retry(monkeypatch):
    monkeypatch.setattr(karriere_bw_mod.time, "sleep", lambda *_: None)
    respx.get(karriere_bw_mod.API_URL).mock(
        return_value=httpx.Response(200, json=json.loads(_load("karriere_bw_page2.json")))
    )
    respx.get(url__startswith="https://karriere.baden-wuerttemberg.de/de/").mock(return_value=httpx.Response(500))
    src = KarriereBwSource(make_http_client(), KarriereBwCfg())
    postings = list(src.fetch(KB_PROFILE))
    src.enrich_descriptions(postings)
    assert all(p.description == "" for p in postings)
    assert len(src.report.warnings) == 5


# --- stellenanzeigen ---------------------------------------------------------


class _FakeResponse:
    def __init__(self, status: int, text: str = "") -> None:
        self.status_code = status
        self.text = text
        self.headers: dict[str, str] = {}


class _FakeSession:
    """Scripted curl_cffi session: one (status, body) per request, last entry repeats."""

    def __init__(self, script: list[tuple[int, str]]) -> None:
        self._script = list(script)
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params or {}))
        status, body = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        return _FakeResponse(status, body)

    def close(self):
        pass


SA_PROFILE = Profile(target_titles=["Redakteur"], locations=[{"wo": "Pforzheim", "umkreis_km": 50}])


def _stellenanzeigen(monkeypatch, session: _FakeSession, **cfg) -> StellenanzeigenSource:
    monkeypatch.setattr("stellenradar.sources.stellenanzeigen.time.sleep", lambda *_: None)
    src = StellenanzeigenSource(StellenanzeigenCfg(**cfg))
    src._new_session = lambda: session
    return src


def test_stellenanzeigen_keeps_the_search_area_and_drops_others(monkeypatch):
    # the same page is served for page 1 and 2: page 2 has no new cards, so paging stops
    session = _FakeSession([(200, _load("stellenanzeigen_search.html"))])
    src = _stellenanzeigen(monkeypatch, session)
    postings = list(src.fetch(SA_PROFILE))
    # Pforzheim 50 km: Pforzheim, Mühlacker, Karlsruhe, Sindelfingen; not Nordhorn/Hamburg/München
    assert {p.city for p in postings} == {"Pforzheim", "Mühlacker", "Karlsruhe", "Sindelfingen"}
    assert "stellenanzeigen: 3 postings outside the search area skipped" in src.report.warnings
    p = next(p for p in postings if p.source_id == "sde-132488")
    assert p.company == "J. Esslinger GmbH & Co. KG"
    assert p.title == "Online-Redakteur (m/w/d)"
    assert p.city == "Pforzheim"
    assert p.url == "https://www.stellenanzeigen.de/job/online-redakteur-m-w-d-pforzheim-sde-132488/"
    assert p.source_kind == SourceKind.scraper
    assert len(session.calls) == 2
    assert session.calls[0][1] == {"fulltext": "Redakteur", "page": 1}
    assert src.report.fetched == 14  # 7 cards on each of the two pages
    assert src.report.yielded == 4
    assert src.report.errors == []


def test_stellenanzeigen_id_is_job_id_not_city_digits(monkeypatch):
    # slug ".../pr-redakteur-m-w-d-nordhorn-16428433/": the id is 16428433, not "nordhorn-16428433"
    session = _FakeSession([(200, _load("stellenanzeigen_search.html"))])
    src = _stellenanzeigen(monkeypatch, session)
    nordhorn = Profile(target_titles=["Redakteur"], locations=[{"wo": "Nordhorn", "umkreis_km": 20}])
    ids = {p.source_id for p in src.fetch(nordhorn)}
    assert ids == {"16428433"}


def test_stellenanzeigen_cloudflare_challenge_stops_source(monkeypatch):
    challenge = "<html><title>Attention Required! | Cloudflare</title></html>"
    for status in (403, 200):
        session = _FakeSession([(status, challenge)])
        src = _stellenanzeigen(monkeypatch, session)
        assert list(src.fetch(SA_PROFILE)) == []
        assert len(session.calls) == 1
        assert len(src.report.errors) == 1
        assert src.report.errors[0].startswith("stellenanzeigen: blocked by Cloudflare")


def _seed_stellenanzeigen(conn, now) -> int:
    upsert_posting(
        conn,
        Posting(
            source="stellenanzeigen",
            source_kind=SourceKind.scraper,
            source_id="sde-132488",
            url="https://www.stellenanzeigen.de/job/online-redakteur-m-w-d-pforzheim-sde-132488/",
            title="Online-Redakteur (m/w/d)",
            company="J. Esslinger GmbH & Co. KG",
            city="Pforzheim",
        ),
        now,
    )
    return conn.execute("SELECT id FROM postings").fetchone()[0]


def test_stellenanzeigen_enrich_pending_reads_ad_iframe(conn, now, monkeypatch):
    posting_id = _seed_stellenanzeigen(conn, now)
    session = _FakeSession([(200, _load("stellenanzeigen_detail.html")), (200, _load("stellenanzeigen_iframe.html"))])
    src = _stellenanzeigen(monkeypatch, session)
    src.enrich_pending(conn, now)
    desc = conn.execute("SELECT description FROM postings WHERE id = ?", (posting_id,)).fetchone()[0]
    assert "Das bringst du mit" in desc and len(desc) > 200
    assert "relaxx.center/t.png" not in desc  # tracking pixel removed
    assert conn.execute("SELECT description FROM jobs").fetchone()[0] == desc
    # the iframe URL comes from the detail page's iframe src (absolute, with its query)
    assert session.calls[1][0].startswith("https://www.stellenanzeigen.de/api/jobs/iframe/?jobId=SDE-132488")


def test_stellenanzeigen_enrich_without_iframe_burns_attempt_but_block_does_not(conn, now, monkeypatch):
    posting_id = _seed_stellenanzeigen(conn, now)
    src = _stellenanzeigen(monkeypatch, _FakeSession([(200, "<html><main>nav only</main></html>")]))
    src.enrich_pending(conn, now)
    assert conn.execute("SELECT desc_attempts FROM postings WHERE id = ?", (posting_id,)).fetchone()[0] == 1
    src = _stellenanzeigen(monkeypatch, _FakeSession([(403, "<title>Attention Required! | Cloudflare</title>")]))
    src.enrich_pending(conn, now)
    assert conn.execute("SELECT desc_attempts FROM postings WHERE id = ?", (posting_id,)).fetchone()[0] == 1


# --- xing --------------------------------------------------------------------

FLARE_URL = "http://localhost:8191/v1"
XING_PROFILE = Profile(target_titles=["Redakteur"], locations=[{"wo": "Stuttgart", "umkreis_km": 50}])


def _flare_ok(html: str) -> httpx.Response:
    return httpx.Response(200, json={"status": "ok", "solution": {"status": 200, "response": html}})


def _flare_error() -> httpx.Response:
    return httpx.Response(500, json={"status": "error", "message": "Error solving the challenge. Timeout"})


class _RaisingSession:
    def get(self, url, params=None, timeout=None):
        raise RuntimeError("connection reset")

    def close(self):
        pass


def _xing(monkeypatch, session, **cfg) -> XingSource:
    """Xing source whose direct requests go to the fake `session`."""
    monkeypatch.setattr("stellenradar.sources.xing.time.sleep", lambda *_: None)
    src = XingSource(XingCfg(**cfg), "http://localhost:8191")
    src._new_session = lambda: session
    return src


def test_xing_maps_native_cards_and_skips_external(monkeypatch):
    session = _FakeSession([(200, _load("xing_search.html"))])
    src = _xing(monkeypatch, session)
    postings = list(src.fetch(XING_PROFILE))
    assert [p.source_id for p in postings] == ["xing-159110187", "xing-159057200"]
    first, second = postings
    assert first.title == "Crossmedia Redakteur (m/w/d)"
    assert first.company == "Staatliche Toto-Lotto GmbH Baden-Württemberg"
    assert first.city == "Stuttgart" == first.location_raw
    assert first.url == "https://www.xing.com/jobs/stuttgart-crossmedia-redakteur-159110187"
    assert first.source == "xing" and first.source_kind == SourceKind.scraper
    assert second.city == "Pforzheim"
    assert src.report.fetched == 3 and src.report.yielded == 2
    assert "xing: 1 external partner cards skipped" in src.report.warnings
    assert src.report.errors == []
    # one request (3 cards < 20 per page ends paging), direct, no FlareSolverr
    assert len(session.calls) == 1
    assert session.calls[0][0] == "https://www.xing.com/jobs/search?keywords=Redakteur&location=Stuttgart&radius=50&page=1"


CHALLENGE_PAGE = "<html><head><title>Just a moment...</title></head></html>"


@respx.mock
def test_xing_cloudflare_challenge_falls_back_to_flaresolverr(monkeypatch):
    page = "".join(_xing_card(i) for i in range(20))
    route = respx.post(FLARE_URL).mock(return_value=_flare_ok(page))
    session = _FakeSession([(403, CHALLENGE_PAGE)])
    src = _xing(monkeypatch, session, max_pages=2)
    postings = list(src.fetch(XING_PROFILE))
    assert len(postings) == 20
    assert "xing: Cloudflare challenge on direct request; using FlareSolverr" in src.report.warnings
    assert src.report.warnings.count("xing: Cloudflare challenge on direct request; using FlareSolverr") == 1
    # page 1 was tried direct once; page 2 went straight to FlareSolverr
    assert len(session.calls) == 1
    assert route.call_count == 2
    assert json.loads(route.calls[1].request.content)["url"].endswith("&page=2")
    assert src.report.errors == []


@respx.mock
def test_xing_flaresolverr_error_after_direct_challenge_yields_nothing_and_one_error(monkeypatch):
    respx.post(FLARE_URL).mock(return_value=_flare_error())
    src = _xing(monkeypatch, _FakeSession([(200, CHALLENGE_PAGE)]))
    assert list(src.fetch(XING_PROFILE)) == []
    assert len(src.report.errors) == 1
    assert src.report.errors[0].startswith("xing: flaresolverr ")


def test_xing_target_http_error_is_a_failure(monkeypatch):
    src = _xing(monkeypatch, _FakeSession([(500, "x")]))
    assert list(src.fetch(XING_PROFILE)) == []
    assert len(src.report.errors) == 1
    assert src.report.errors[0].startswith("xing: HTTP 500 for ")


def _seed_xing(conn, now) -> int:
    upsert_posting(
        conn,
        Posting(
            source="xing",
            source_kind=SourceKind.scraper,
            source_id="xing-159057200",
            url="https://www.xing.com/jobs/pforzheim-online-redakteur-159057200",
            title="Online-Redakteur (m/w/d)",
            company="J. Esslinger GmbH & Co. KG",
            city="Pforzheim",
        ),
        now,
    )
    return conn.execute("SELECT id FROM postings").fetchone()[0]


def test_xing_enrich_pending_writes_description_and_posted_at(conn, now, monkeypatch):
    posting_id = _seed_xing(conn, now)
    src = _xing(monkeypatch, _FakeSession([(200, _load("xing_detail.html"))]))
    src.enrich_pending(conn, now)
    row = conn.execute("SELECT description, posted_at FROM postings WHERE id = ?", (posting_id,)).fetchone()
    assert len(row["description"]) > 200 and "Verstärke unser Team" in row["description"]
    assert row["posted_at"] == "2026-12-06"
    assert conn.execute("SELECT description FROM jobs").fetchone()[0] == row["description"]


def test_xing_enrich_request_failure_does_not_burn_attempts_but_missing_json_ld_does(conn, now, monkeypatch):
    posting_id = _seed_xing(conn, now)
    src = _xing(monkeypatch, _RaisingSession())
    src.enrich_pending(conn, now)
    attempts = "SELECT desc_attempts FROM postings WHERE id = ?"
    assert conn.execute(attempts, (posting_id,)).fetchone()[0] == 0
    src = _xing(monkeypatch, _FakeSession([(200, "<html><body>no json-ld</body></html>")]))
    src.enrich_pending(conn, now)
    assert conn.execute(attempts, (posting_id,)).fetchone()[0] == 1


def _seed_xing_batch(conn, now, count: int) -> list[int]:
    """Seed `count` active, description-less Xing postings (one batch timestamp)."""
    ids = []
    for i in range(count):
        source_id = f"xing-{100 + i}"
        upsert_posting(
            conn,
            Posting(
                source="xing",
                source_kind=SourceKind.scraper,
                source_id=source_id,
                url=f"https://www.xing.com/jobs/stuttgart-redakteur-{100 + i}",
                title=f"Redakteur {i}",
                company=f"Acme {i} GmbH",
                city="Stuttgart",
            ),
            now,
        )
        ids.append(
            conn.execute("SELECT id FROM postings WHERE source_id = ?", (source_id,)).fetchone()[0]
        )
    return ids


def test_xing_enrich_pending_processes_oldest_first(conn, now, monkeypatch):
    # Regression: ordering by first_seen_at DESC, id DESC starved the oldest
    # postings whenever one batch exceeded detail_max_per_run.
    ids = _seed_xing_batch(conn, now, 5)
    src = _xing(monkeypatch, _FakeSession([(200, _load("xing_detail.html"))]), detail_max_per_run=2)
    src.enrich_pending(conn, now)
    filled = {
        row["id"]
        for row in conn.execute("SELECT id FROM postings WHERE description != ''").fetchall()
    }
    assert filled == {ids[0], ids[1]}  # oldest first, not newest
    # the backlog beyond the window is visible in the warnings
    assert any("3 more descriptions pending" in w for w in src.report.warnings)


def test_xing_enrich_pending_request_failure_records_error(conn, now, monkeypatch):
    # A detail fetch that fails must surface as an error (it used to vanish),
    # but must not burn desc_attempts.
    posting_id = _seed_xing(conn, now)
    src = _xing(monkeypatch, _RaisingSession())
    src.enrich_pending(conn, now)
    assert conn.execute("SELECT desc_attempts FROM postings WHERE id = ?", (posting_id,)).fetchone()[0] == 0
    assert any(e.startswith("xing: ") for e in src.report.errors)


def test_xing_location_suffix_is_stripped_even_for_negative_counts():
    from stellenradar.sources.xing import parse_cards

    def card(location: str) -> str:
        return (
            '<article data-testid="job-search-result"><a href="/jobs/stuttgart-redakteur-1"></a>'
            '<h2 data-testid="job-teaser-list-title">Redakteur</h2><p class="x-Company-y">Acme</p>'
            f'<div class="multi-location-display-z">{location}</div></article>'
        )

    cards, external = parse_cards(card("Stuttgart , Karlsruhe + -1 weitere") + card("Ulm + 3 weitere"))
    assert external == 0
    assert [(c.city, c.location_raw) for c in cards] == [
        ("Stuttgart", "Stuttgart , Karlsruhe"),
        ("Ulm", "Ulm"),
    ]



def test_greenhouse_content_is_unescaped_before_markdown():
    job = {
        "id": 1,
        "title": "Engineer",
        "absolute_url": "https://boards.greenhouse.io/x/jobs/1",
        "location": {"name": "Berlin"},
        "content": "&lt;h2&gt;About&lt;/h2&gt;&lt;p&gt;x&lt;/p&gt;",
    }
    posting = GreenhouseSource(make_http_client(), GreenhouseCfg(boards=["x"]))._map_job(job, "x")
    assert posting is not None
    assert "## About" in posting.description
    assert "<h2>" not in posting.description


def test_stellenanzeigen_slug_fallback_matches_data_jobid_forms():
    from stellenradar.sources.stellenanzeigen import parse_cards

    def card(href: str) -> str:
        return (
            f'<div class="jat-wrapper"><a class="jat-position-title-link" href="{href}">Titel</a>'
            '<span class="jat-company-name-text">Firma</span><span class="jat-locations-text">Ort</span></div>'
        )

    cards = parse_cards(
        card("/job/foo-bar-nordhorn-16428433/") + card("/job/online-redakteur-pforzheim-sde-132488/")
    )
    assert [c.source_id for c in cards] == ["16428433", "sde-132488"]


def test_stellenanzeigen_missing_detail_page_burns_attempt_without_blocking(conn, now, monkeypatch):
    posting_id = _seed_stellenanzeigen(conn, now)
    src = _stellenanzeigen(monkeypatch, _FakeSession([(404, "")]))
    src.enrich_pending(conn, now)
    assert conn.execute("SELECT desc_attempts FROM postings WHERE id = ?", (posting_id,)).fetchone()[0] == 1
    assert src._blocked is False
    assert src.report.errors == []


def test_stellenanzeigen_server_error_retries_once_then_reports_the_status(conn, now, monkeypatch):
    posting_id = _seed_stellenanzeigen(conn, now)
    session = _FakeSession([(503, ""), (503, "")])
    src = _stellenanzeigen(monkeypatch, session)
    src.enrich_pending(conn, now)
    assert len(session.calls) == 2
    assert src.report.errors == [f"stellenanzeigen: HTTP 503 for {session.calls[0][0]}"]
    assert "Cloudflare" not in " ".join(src.report.errors)
    assert conn.execute("SELECT desc_attempts FROM postings WHERE id = ?", (posting_id,)).fetchone()[0] == 0


def test_stellenanzeigen_transient_server_error_recovers_on_retry(monkeypatch):
    session = _FakeSession([(503, ""), (200, _load("stellenanzeigen_search.html"))])
    src = _stellenanzeigen(monkeypatch, session, max_pages=1)
    assert list(src.fetch(SA_PROFILE))
    assert src.report.errors == []


def test_stellenanzeigen_short_last_page_is_complete(monkeypatch):
    html = (
        '<div class="jat-wrapper" data-jobid="SDE-1">'
        '<a class="jat-position-title-link" href="/job/redakteur-pforzheim-sde-1/">Redakteur</a>'
        '<span class="jat-company-name-text">Acme</span>'
        '<span class="jat-locations-text">Pforzheim</span></div>'
    )
    session = _FakeSession([(200, html), (404, "")])
    src = _stellenanzeigen(monkeypatch, session, max_pages=3)
    postings = list(src.fetch(SA_PROFILE))
    assert len(postings) == 1
    assert len(session.calls) == 2
    cov = src.report.queries[query_key({"fulltext": "Redakteur"})]
    assert cov.complete is True
    assert cov.seen == {"sde-1"}
    assert src.report.truncated is False


def test_stellenanzeigen_truncated_crawl_is_flagged(monkeypatch):
    # every page brings cards the crawler has not seen: max_pages cuts the crawl short
    pages = [
        _load("stellenanzeigen_search.html"),
        _load("stellenanzeigen_search.html").replace("sde-132488", "sde-999001").replace("132488", "999001"),
    ]
    session = _FakeSession([(200, pages[0]), (200, pages[1])])
    src = _stellenanzeigen(monkeypatch, session, max_pages=2)
    list(src.fetch(SA_PROFILE))
    assert src.report.truncated is True
    assert src.report.queries[query_key({"fulltext": "Redakteur"})].complete is False


def _xing_card(i: int) -> str:
    return (
        f'<article data-testid="job-search-result"><a href="/jobs/stuttgart-redakteur-{1000 + i}"></a>'
        '<h2 data-testid="job-teaser-list-title">R&amp;D Redakteur</h2><p class="x-Company-y">Acme</p>'
        '<div class="multi-location-display-z">Stuttgart</div></article>'
    )


def test_xing_cross_query_dedup_does_not_stop_a_later_query(monkeypatch):
    profile = Profile(target_titles=["A", "B"], locations=[{"wo": "Stuttgart", "umkreis_km": 50}])
    pages = [
        "".join(_xing_card(i) for i in range(20)),
        "".join(_xing_card(i) for i in range(20, 22)),
        "".join(_xing_card(i) for i in range(20)),
        _xing_card(30),
    ]
    session = _FakeSession([(200, page) for page in pages])
    src = _xing(monkeypatch, session, max_pages=3)
    postings = list(src.fetch(profile))

    assert len(session.calls) == 4
    assert len(postings) == 23
    assert "xing-1030" in {p.source_id for p in postings}
    q1 = src.report.queries[query_key({"keywords": "A", "location": "Stuttgart", "radius": 50})]
    q2 = src.report.queries[query_key({"keywords": "B", "location": "Stuttgart", "radius": 50})]
    assert q1.complete is True and q2.complete is True
    assert q1.seen == {f"xing-{1000 + i}" for i in range(22)}
    assert q2.seen == {f"xing-{1000 + i}" for i in range(20)} | {"xing-1030"}
    assert src.report.truncated is False


def test_xing_full_last_page_marks_crawl_truncated(monkeypatch):
    page = "".join(_xing_card(i) for i in range(20))
    src = _xing(monkeypatch, _FakeSession([(200, page)]), max_pages=1)
    postings = list(src.fetch(XING_PROFILE))
    assert len(postings) == 20
    assert src.report.truncated is True
    assert any("max_pages=1 reached" in w for w in src.report.warnings)
    assert postings[0].title == "R&D Redakteur"
    assert next(iter(src.report.queries.values())).complete is False


def test_xing_short_page_is_not_truncated(monkeypatch):
    src = _xing(monkeypatch, _FakeSession([(200, _xing_card(1))]), max_pages=1)
    list(src.fetch(XING_PROFILE))
    assert src.report.truncated is False
    assert next(iter(src.report.queries.values())).complete is True


def test_xing_title_is_not_double_unescaped():
    from stellenradar.sources.xing import parse_cards

    html = _xing_card(1).replace("R&amp;D", "R&amp;amp;D")
    cards, _ = parse_cards(html)
    assert cards[0].title == "R&amp;D Redakteur"


def test_xing_enrich_sets_job_first_posted_at(conn, now, monkeypatch):
    _seed_xing(conn, now)
    _xing(monkeypatch, _FakeSession([(200, _load("xing_detail.html"))])).enrich_pending(conn, now)
    assert conn.execute("SELECT first_posted_at FROM jobs").fetchone()[0] == "2026-12-06"


def test_karriere_bw_gives_up_after_max_attempts_keeping_the_summary(monkeypatch):
    monkeypatch.setattr(karriere_bw_mod.time, "sleep", lambda *_: None)
    with respx.mock:
        respx.get(karriere_bw_mod.API_URL).mock(
            return_value=httpx.Response(200, json=json.loads(_load("karriere_bw_page2.json")))
        )
        respx.get(url__startswith="https://karriere.baden-wuerttemberg.de/de/").mock(
            return_value=httpx.Response(404)
        )
        src = KarriereBwSource(make_http_client(), KarriereBwCfg(), lambda source, sid: 2)
        postings = list(src.fetch(KB_PROFILE))
        summaries = {p.source_id: p.description for p in postings}
        src.enrich_descriptions(postings)
    assert all(p.description == summaries[p.source_id] and p.description for p in postings)
    assert sorted(src.failed_details) == sorted(summaries)
    assert any("giving up" in w for w in src.report.warnings)


# --- search generation: remote_only, angebotsart, per-search paging -----------------


@respx.mock
def test_ba_remote_only_searches_germany_wide_fully_remote():
    route = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json={"maxErgebnisse": 0}))
    profile = Profile(target_titles=["Redakteur"], remote="remote_only")
    list(ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg()).fetch(profile))
    params = dict(route.calls[0].request.url.params)
    assert params["homeoffice"] == "prozentual_100"
    assert "wo" not in params and "umkreis" not in params


@respx.mock
def test_ba_student_profile_also_searches_ausbildung_and_praktikum():
    route = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, json={"maxErgebnisse": 0}))
    for seniority, expected in ((["mid"], ["1"]), (["student", "junior"], ["1", "4", "34"])):
        route.calls.clear()
        profile = Profile(target_titles=["Informatik"], seniority=seniority, locations=[{"wo": "Berlin"}])
        list(ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg()).fetch(profile))
        assert [c.request.url.params["angebotsart"] for c in route.calls] == expected


@respx.mock
def test_ba_stop_condition_counts_each_search_on_its_own():
    # report.fetched accumulates over searches; the second search must still page to its end
    items = json.loads(_load("ba_search.json"))["ergebnisliste"][:5]

    def handler(request):
        was, page = request.url.params["was"], int(request.url.params["page"])
        tagged = [dict(i, referenznummer=f"{was}-{page}-{n}") for n, i in enumerate(items)]
        return httpx.Response(200, json={"ergebnisliste": tagged, "maxErgebnisse": 10})

    route = respx.get(SEARCH_URL).mock(side_effect=handler)
    profile = Profile(target_titles=["A", "B"], locations=[{"wo": "Berlin"}])
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg(page_size=5))
    list(src.fetch(profile))
    assert [(c.request.url.params["was"], c.request.url.params["page"]) for c in route.calls] == [
        ("A", "1"), ("A", "2"), ("B", "1"), ("B", "2")
    ]


def test_xing_remote_only_uses_the_remote_filter(monkeypatch):
    session = _FakeSession([(200, _load("xing_search.html"))])
    profile = Profile(target_titles=["Redakteur"], remote="remote_only")
    postings = list(_xing(monkeypatch, session).fetch(profile))
    assert session.calls[0][0] == (
        "https://www.xing.com/jobs/search?keywords=Redakteur&location=Germany"
        "&remoteOption=FULL_REMOTE.050e26&page=1"
    )
    assert postings and all(p.remote is True for p in postings)


def test_linkedin_remote_only_uses_the_remote_filter(monkeypatch):
    from stellenradar.config import LinkedInCfg
    from stellenradar.sources.linkedin import LinkedInSource

    monkeypatch.setattr("stellenradar.sources.linkedin.time.sleep", lambda *_: None)
    seen: list[dict] = []

    class _Session:
        def get(self, url, params=None, timeout=None, proxies=None):
            seen.append(params or {})
            return _FakeResponse(200, "")

        def close(self):
            pass

    src = LinkedInSource(LinkedInCfg())
    src._new_session = lambda: _Session()
    list(src.fetch(Profile(target_titles=["Redakteur"], remote="remote_only")))
    assert seen[0]["location"] == "Germany" and seen[0]["f_WT"] == "2"
    assert "distance" not in seen[0]


def test_jobspy_remote_only_asks_for_remote_jobs(monkeypatch):
    import sys
    import types

    import pandas as pd

    from stellenradar.config import JobSpyCfg
    from stellenradar.sources.jobspy_source import JobSpySource

    calls: list[dict] = []

    def fake_scrape_jobs(**kwargs):
        calls.append(kwargs)
        return pd.DataFrame([{"id": "in-1", "title": "Redakteur", "company": "Acme", "location": "Berlin"}])

    monkeypatch.setitem(sys.modules, "jobspy", types.SimpleNamespace(scrape_jobs=fake_scrape_jobs))
    postings = list(JobSpySource(JobSpyCfg()).fetch(Profile(target_titles=["Redakteur"], remote="remote_only")))
    assert calls[0]["location"] == "Germany" and calls[0]["is_remote"] is True
    assert "distance" not in calls[0]
    assert postings[0].remote is True


def test_empty_ats_lists_build_no_source():
    from stellenradar.config import AppConfig, Settings
    from stellenradar.sources import build_sources

    names = {s.name for s in build_sources(AppConfig(), Settings(_env_file=None), make_http_client())}
    assert not names & {"greenhouse", "lever", "personio"}
    cfg = AppConfig.model_validate({"sources": {"greenhouse": {"boards": ["n26"]}}})
    assert "greenhouse" in {s.name for s in build_sources(cfg, Settings(_env_file=None), make_http_client())}


@respx.mock
def test_ba_detail_cap_fetches_the_first_n_and_warns(monkeypatch):
    from stellenradar.sources import arbeitsagentur as ba_mod

    monkeypatch.setattr(ba_mod.time, "sleep", lambda *_: None)
    detail = respx.get(url__startswith=ba_mod.DETAIL_URL).mock(
        return_value=httpx.Response(200, json={"stellenangebotsBeschreibung": "Text"})
    )
    src = ArbeitsagenturSource(make_http_client(), ArbeitsagenturCfg(detail_max_per_run=2))
    postings = [
        Posting(source="arbeitsagentur", source_kind=SourceKind.api, source_id=f"r{i}", url="u", title="t", company="c")
        for i in range(5)
    ]
    src.enrich_descriptions(postings)
    assert detail.call_count == 2
    assert "arbeitsagentur: 3 more descriptions pending" in src.report.warnings
