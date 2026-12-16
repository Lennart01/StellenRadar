import sqlite3

import pytest

from stellenradar.config import LinkedInCfg
from stellenradar.dedup import upsert_posting
from stellenradar.models import Posting, SourceKind
from stellenradar.profile import Profile
from stellenradar.sources.linkedin import LinkedInSource

PROFILE = Profile(
    target_titles=["Cloud Engineer"],
    locations=[{"wo": "Karlsruhe", "umkreis_km": 25}],
)


def _card(i: int) -> str:
    return f"""
    <li>
      <div class="base-search-card" data-entity-urn="urn:li:jobPosting:{1000 + i}">
        <h3 class="base-search-card__title">Cloud Engineer {i}</h3>
        <h4 class="base-search-card__subtitle"><a href="#">Acme {i}</a></h4>
        <span class="job-search-card__location">Karlsruhe, Germany</span>
        <time datetime="2026-12-0{i % 9 + 1}"></time>
      </div>
    </li>"""


def _search_page(count: int = 10, offset: int = 0) -> str:
    return "<html><body>" + "".join(_card(offset + i) for i in range(count)) + "</body></html>"


class FakeResponse:
    def __init__(self, status: int, text: str = "") -> None:
        self.status_code = status
        self.text = text


class FakeSession:
    """Scripted session: list of (status, body) per request."""

    def __init__(self, script: list[tuple[int, str]]) -> None:
        self._script = list(script)
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, params=None, timeout=None, proxies=None):
        self.calls.append((url, params or {}))
        status, body = self._script.pop(0) if self._script else (200, "")
        return FakeResponse(status, body)

    def close(self):
        pass


@pytest.fixture
def source(monkeypatch) -> LinkedInSource:
    monkeypatch.setattr("stellenradar.sources.linkedin.time.sleep", lambda *_: None)
    return LinkedInSource(LinkedInCfg())


def _install(source: LinkedInSource, session: FakeSession) -> None:
    source._new_session = lambda: session


def test_fetch_parses_cards(source):
    session = FakeSession([(200, _search_page(10)), (200, _search_page(3, offset=10))])
    _install(source, session)
    postings = list(source.fetch(PROFILE))
    assert len(postings) == 13
    first = postings[0]
    assert first.source == "linkedin"
    assert first.source_id.startswith("li-")
    assert first.source_kind == SourceKind.scraper
    assert first.url == f"https://www.linkedin.com/jobs/view/{first.source_id[3:]}"
    assert first.title == "Cloud Engineer 0"
    assert first.company == "Acme 0"
    assert first.city == "Karlsruhe"
    assert first.location_raw == "Karlsruhe, Germany"
    assert first.posted_at is not None
    assert source.report.fetched == 13
    assert source.report.yielded == 13
    # pagination stopped: page 2 had fewer than 10 cards
    assert len(session.calls) == 2


def test_fetch_429_exhaustion_keeps_page_one(source):
    session = FakeSession([(200, _search_page(10))] + [(429, "")] * 8)
    _install(source, session)
    postings = list(source.fetch(PROFILE))
    assert len(postings) == 10
    assert source.report.truncated
    assert any("throttled (429 x8)" in w for w in source.report.warnings)
    assert source.report.errors == []
    assert not source._blocked


def test_three_consecutive_throttled_requests_abort(monkeypatch):
    monkeypatch.setattr("stellenradar.sources.linkedin.time.sleep", lambda *_: None)
    src = LinkedInSource(LinkedInCfg(max_titles=3))
    _install(src, FakeSession([(429, "")] * 24))
    profile = Profile(target_titles=["A", "B", "C"], locations=[{"wo": "Karlsruhe", "umkreis_km": 50}])
    assert list(src.fetch(profile)) == []
    assert src._blocked
    assert len(src.report.errors) == 1
    assert "3 consecutive requests" in src.report.errors[0]


def test_each_attempt_uses_fresh_session(source):
    sessions: list[FakeSession] = []
    scripts = [[(429, "")], [(429, "")], [(200, _search_page(3))]]

    def factory():
        s = FakeSession(scripts[len(sessions)])
        sessions.append(s)
        return s

    source._new_session = factory
    postings = list(source.fetch(PROFILE))
    assert len(sessions) == 3
    assert len(postings) == 3


def test_fetch_429_then_success(source):
    session = FakeSession([(200, _search_page(10)), (429, ""), (200, _search_page(5, offset=10))])
    _install(source, session)
    postings = list(source.fetch(PROFILE))
    assert len(postings) == 15
    assert source.report.errors == []


def _seed_two_postings(conn: sqlite3.Connection, now: str) -> list[int]:
    ids = []
    for i in range(2):
        p = Posting(
            source="linkedin",
            source_kind=SourceKind.scraper,
            source_id=f"li-{2000 + i}",
            url=f"https://www.linkedin.com/jobs/view/{2000 + i}",
            title=f"Cloud Engineer {i}",
            company="Acme",
            city="Karlsruhe",
            description="",
        )
        upsert_posting(conn, p, now)
        ids.append(conn.execute("SELECT id FROM postings WHERE source_id = ?", (p.source_id,)).fetchone()[0])
    return ids


DETAIL_HTML = """
<html><body>
<div class="show-more-less-html__markup">
  <p>We build platforms. Kubernetes, Terraform, CI/CD.</p>
</div>
</body></html>"""
NO_DIV_HTML = "<html><body><p>no description here</p></body></html>"


def test_enrich_pending_writes_description(conn, now, monkeypatch):
    monkeypatch.setattr("stellenradar.sources.linkedin.time.sleep", lambda *_: None)
    _seed_two_postings(conn, now)
    src = LinkedInSource(LinkedInCfg())
    _install(src, FakeSession([(200, DETAIL_HTML), (200, DETAIL_HTML)]))
    src.enrich_pending(conn, now)
    descs = [r[0] for r in conn.execute("SELECT description FROM postings ORDER BY id").fetchall()]
    assert all("Kubernetes" in d for d in descs)
    job_desc = conn.execute("SELECT description FROM jobs").fetchone()[0]
    assert "Kubernetes" in job_desc
    assert any("descriptions fetched: 2/2" in w for w in src.report.warnings)


def test_enrich_pending_429_does_not_burn_attempts(conn, now, monkeypatch):
    monkeypatch.setattr("stellenradar.sources.linkedin.time.sleep", lambda *_: None)
    _seed_two_postings(conn, now)
    src = LinkedInSource(LinkedInCfg())
    _install(src, FakeSession([(429, "")] * 16))
    src.enrich_pending(conn, now)
    attempts = [r[0] for r in conn.execute("SELECT desc_attempts FROM postings ORDER BY id").fetchall()]
    assert attempts == [0, 0]
    assert any("(2 throttled)" in w for w in src.report.warnings)


def test_enrich_pending_missing_div_increments_attempts(conn, now, monkeypatch):
    monkeypatch.setattr("stellenradar.sources.linkedin.time.sleep", lambda *_: None)
    _seed_two_postings(conn, now)
    src = LinkedInSource(LinkedInCfg())
    _install(src, FakeSession([(200, NO_DIV_HTML)]))
    src.enrich_pending(conn, now)
    attempts = [r[0] for r in conn.execute("SELECT desc_attempts FROM postings ORDER BY id").fetchall()]
    assert attempts == [1, 1]  # script exhausted -> FakeSession returns 200 with empty body