from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

from stellenradar import kununu
from stellenradar.config import AppConfig, KununuCfg
from stellenradar.kununu import best_match, enrich_companies, parse_salary_ranges, parse_search
from stellenradar.llm.client import LLMOutputError
from stellenradar.llm.salary import SalaryEstimate, estimate_pending, pending_estimates

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH = (FIXTURES / "kununu_search.html").read_text()
GEHALT = (FIXTURES / "kununu_gehalt.html").read_text()
CHALLENGE = "<html><title>Human Verification</title><script>window.gokuProps={}</script></html>"
TOKEN = "11111111-2222-3333-4444-555555555555:AAAA+/=:BBBB+/="
NEW = "99999999-2222-3333-4444-555555555555:CCCC:DDDD"
COOKIE_DUMP = (
    "kununu_op=abc; _ga=GA1.1.123; aws-waf-token=0a1b2c3d-1111-2222-3333-444455556666:EQoAfXyz+/=:Abc/def+9=; "
    "_vwo_sn=1%3A2\nnewrelic=eyJ2IjpbMCwxXX0="
)


def _seed(conn, company: str, score: float | None, *, rated: bool = True) -> int:
    cur = conn.execute(
        """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm, first_seen_at,
                             last_seen_at, description, keyword_score, llm_score, final_score)
           VALUES (?, 'Python Entwickler', ?, 'python entwickler', ?, 't', 't', 'Beschreibung', ?, ?, ?)""",
        (
            f"fp-{company}-{score}-{rated}",
            company,
            kununu.norm_company(company),
            score,
            score if rated else None,
            score,
        ),
    )
    conn.commit()
    return cur.lastrowid


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("stellenradar.kununu.time.sleep", lambda *_: None)


class _Resp:
    def __init__(self, status: int, text: str, headers: dict | None = None) -> None:
        self.status_code = status
        self.text = text
        self.headers = headers or {}


def _challenge() -> _Resp:
    return _Resp(202, CHALLENGE, {"x-amzn-waf-action": "challenge"})


class _FakeSession:
    """Records (url, cookies); `responder(url, cookies)` decides the answer."""

    def __init__(self, responder) -> None:
        self.calls: list[tuple[str, dict | None]] = []
        self._responder = responder
        self.closed = False

    def get(self, url, cookies=None, timeout=None):
        self.calls.append((url, cookies))
        return self._responder(url, cookies)

    def close(self) -> None:
        self.closed = True


def _ok(url: str, cookies) -> _Resp:
    return _Resp(200, GEHALT if url.endswith("/gehalt") else SEARCH)


def _install(monkeypatch, responder=_ok) -> _FakeSession:
    session = _FakeSession(responder)
    monkeypatch.setattr("stellenradar.kununu._new_session", lambda: session)
    return session


def test_best_match_prefers_the_company_with_matching_legal_form_and_most_reviews() -> None:
    profiles = parse_search(SEARCH)
    assert best_match("inovex GmbH", profiles).slug == "inovex1"
    assert best_match("Acme AG", profiles) is None
    assert best_match("", profiles) is None


def test_parse_salary_ranges() -> None:
    assert parse_salary_ranges(GEHALT)[0] == {
        "role": "Softwareentwickler:in",
        "min": 53400,
        "max": 108100,
        "median": 68000,
        "average": 69300,
        "entries": 32,
    }


def test_parse_salary_ranges_without_data_is_empty_but_missing_next_data_raises() -> None:
    assert parse_salary_ranges('<script id="__NEXT_DATA__">{"props": {}}</script>') == []
    with pytest.raises(kununu.KununuParseError):
        parse_salary_ranges("<html></html>")


def test_enrich_companies_looks_up_only_qualifying_employers(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "inovex GmbH", 60)
    _seed(conn, "Other", 50)  # not strictly above 50
    _seed(conn, "Unrated GmbH", 80, rated=False)
    kununu.save_token(tmp_path, TOKEN)
    session = _install(monkeypatch)

    report = enrich_companies(conn, tmp_path, KununuCfg())

    assert report.errors == []
    assert report.looked_up == 1
    rows = conn.execute("SELECT * FROM kununu_companies").fetchall()
    assert len(rows) == 1
    assert (rows[0]["query"], rows[0]["slug"], rows[0]["score"]) == ("inovex GmbH", "inovex1", 4.7)
    assert len(json.loads(rows[0]["salary_ranges_json"])) == 2
    assert [url for url, _ in session.calls] == [
        "https://www.kununu.com/de/search?q=inovex+GmbH",
        "https://www.kununu.com/de/inovex1/gehalt",
    ]
    assert all(cookies == {"aws-waf-token": TOKEN} for _, cookies in session.calls)
    assert session.closed


def test_enrich_companies_stores_not_found(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "Acme AG", 70)
    kununu.save_token(tmp_path, TOKEN)
    _install(monkeypatch)
    report = enrich_companies(conn, tmp_path, KununuCfg())
    assert report.not_found == 1
    row = conn.execute("SELECT * FROM kununu_companies").fetchone()
    assert row["slug"] is None
    assert row["salary_ranges_json"] == "[]"


def test_enrich_companies_without_qualifying_jobs_makes_no_request(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "Other", 50)
    session = _install(monkeypatch)
    report = enrich_companies(conn, tmp_path, KununuCfg())  # no token file either
    assert report.looked_up == 0
    assert report.errors == []
    assert session.calls == []


def test_enrich_companies_without_token_and_prompt_reports_and_requests_nothing(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "inovex GmbH", 60)
    session = _install(monkeypatch)
    report = enrich_companies(conn, tmp_path, KununuCfg())
    assert report.errors == [kununu.NO_TOKEN_MESSAGE]
    assert session.calls == []


def test_enrich_companies_challenge_marks_token_expired_once(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "inovex GmbH", 60)
    kununu.save_token(tmp_path, TOKEN)
    session = _install(monkeypatch, lambda url, cookies: _challenge())
    report = enrich_companies(conn, tmp_path, KununuCfg())
    assert report.errors == [kununu.EXPIRED_MESSAGE]
    assert report.newly_expired is True
    assert len(session.calls) == 2  # first request plus the one retry
    assert conn.execute("SELECT COUNT(*) FROM kununu_companies").fetchone()[0] == 0
    state = kununu.load_token(tmp_path)
    assert state is not None and state.expired_at is not None
    again = enrich_companies(conn, tmp_path, KununuCfg())
    assert again.errors == [kununu.EXPIRED_MESSAGE]
    assert again.newly_expired is False


def test_enrich_companies_asks_for_a_fresh_token_and_retries_the_same_company(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "inovex GmbH", 60)
    kununu.save_token(tmp_path, TOKEN)
    session = _install(
        monkeypatch, lambda url, cookies: _challenge() if cookies == {"aws-waf-token": TOKEN} else _ok(url, cookies)
    )
    reasons: list[str] = []

    def ask(reason: str) -> str:
        reasons.append(reason)
        kununu.save_token(tmp_path, NEW)
        return NEW

    report = enrich_companies(conn, tmp_path, KununuCfg(), ask_token=ask)
    assert report.errors == []
    assert report.looked_up == 1
    assert len(reasons) == 1 and "rejected" in reasons[0]
    assert session.calls[-1][0].endswith("/gehalt")
    assert session.calls[-1][1] == {"aws-waf-token": NEW}
    assert [c for _, c in session.calls].count({"aws-waf-token": NEW}) == 2  # search + gehalt of the same row
    state = kununu.load_token(tmp_path)
    assert state is not None and state.token == NEW and state.expired_at is None


def test_enrich_companies_missing_token_is_requested_from_the_prompt(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "inovex GmbH", 60)
    _install(monkeypatch)
    report = enrich_companies(conn, tmp_path, KununuCfg(), ask_token=lambda reason: NEW)
    assert report.errors == []
    assert report.looked_up == 1


def test_enrich_companies_transient_challenge_is_retried(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "inovex GmbH", 60)
    kununu.save_token(tmp_path, TOKEN)
    seen = {"search": 0}

    def responder(url, cookies):
        if "/search" in url:
            seen["search"] += 1
            if seen["search"] == 1:
                return _challenge()
        return _ok(url, cookies)

    _install(monkeypatch, responder)
    report = enrich_companies(conn, tmp_path, KununuCfg())
    assert report.errors == []
    assert report.looked_up == 1
    assert report.newly_expired is False


def test_enrich_companies_http_error_stops_with_one_error(conn, tmp_path, monkeypatch) -> None:
    _seed(conn, "inovex GmbH", 60)
    _seed(conn, "Other GmbH", 70)
    kununu.save_token(tmp_path, TOKEN)
    session = _install(monkeypatch, lambda url, cookies: _Resp(500, ""))
    report = enrich_companies(conn, tmp_path, KununuCfg())
    assert len(report.errors) == 1 and "HTTP 500" in report.errors[0]
    assert len(session.calls) == 1


def test_parse_token() -> None:
    assert kununu.parse_token(COOKIE_DUMP) == "0a1b2c3d-1111-2222-3333-444455556666:EQoAfXyz+/=:Abc/def+9="
    assert kununu.parse_token(TOKEN) == TOKEN
    assert kununu.parse_token(f"  {TOKEN}\n") == TOKEN
    assert kununu.parse_token("hello") is None


def test_token_prompt_hands_the_answer_to_the_waiting_run() -> None:
    prompt = kununu.TokenPrompt()
    got: list[str | None] = []
    thread = threading.Thread(target=lambda: got.append(prompt.ask("r", 5)))
    thread.start()
    deadline = time.monotonic() + 5
    while prompt.pending() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    pending = prompt.pending()
    assert pending is not None and pending[0] == "r" and pending[1] <= 5
    assert prompt.answer("t") is True
    thread.join(5)
    assert got == ["t"]
    assert prompt.pending() is None


def test_token_prompt_times_out_to_none() -> None:
    prompt = kununu.TokenPrompt()
    assert prompt.ask("r", 0.05) is None
    assert prompt.answer("late") is False
    assert prompt.pending() is None


def test_load_token_ignores_a_corrupt_file(tmp_path) -> None:
    (tmp_path / kununu.TOKEN_FILE).write_text("{not json")
    assert kununu.load_token(tmp_path) is None
    (tmp_path / kununu.TOKEN_FILE).write_text(json.dumps({"token": ""}))
    assert kununu.load_token(tmp_path) is None


def test_pending_companies_refreshes_stale_rows_after_new_ones(conn) -> None:
    _seed(conn, "Fresh GmbH", 90)
    _seed(conn, "Stale GmbH", 70)
    _seed(conn, "New GmbH", 60)
    for name, ts in (("fresh", "2999-01-01T00:00:00+00:00"), ("stale", "2000-01-01T00:00:00+00:00")):
        conn.execute(
            "INSERT INTO kununu_companies (company_norm, query, fetched_at) VALUES (?, ?, ?)", (name, name, ts)
        )
    conn.commit()
    rows = kununu.pending_companies(conn, KununuCfg())
    assert [r["company_norm"] for r in rows] == ["new", "stale"]
    assert kununu.pending_companies(conn, KununuCfg(max_companies_per_run=0)) == []


class FakeClient:
    model = "fake"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0
        self.prompts: list[str] = []

    def chat_json(self, messages, schema):
        self.calls += 1
        self.prompts.append(messages[1]["content"])
        if self.fail:
            raise LLMOutputError("truncated")
        return SalaryEstimate(
            kununu_role="Softwareentwickler:in", estimate_eur=72000, low_eur=65000, high_eur=80000, rationale="x"
        )


def _lookup(conn, company_norm: str = "inovex") -> None:
    conn.execute(
        """INSERT INTO kununu_companies (company_norm, query, slug, country, name, score, reviews,
                                         salary_ranges_json, fetched_at)
           VALUES (?, 'inovex GmbH', 'inovex1', 'de', 'inovex GmbH', 4.7, 232, ?, '2026-12-01T00:00:00+00:00')""",
        (
            company_norm,
            json.dumps(
                [{"role": "Softwareentwickler:in", "min": 53400, "max": 108100, "median": 68000,
                  "average": 69300, "entries": 32}]
            ),
        ),
    )
    conn.commit()


def test_estimate_pending_is_incremental_and_refreshes_with_the_lookup(conn) -> None:
    job_id = _seed(conn, "inovex GmbH", 70)
    cfg = AppConfig()
    assert pending_estimates(conn, cfg) == []  # employer not looked up yet
    _lookup(conn)
    client = FakeClient()
    assert estimate_pending(conn, client, cfg) == 1
    assert "Softwareentwickler:in: min 53400 · median 68000" in client.prompts[0]
    row = conn.execute("SELECT * FROM salary_estimates WHERE job_id = ?", (job_id,)).fetchone()
    assert (row["estimate_eur"], row["kununu_fetched_at"]) == (72000, "2026-12-01T00:00:00+00:00")

    assert estimate_pending(conn, client, cfg) == 0
    assert client.calls == 1

    conn.execute("UPDATE kununu_companies SET fetched_at = '2026-12-20T00:00:00+00:00'")
    conn.commit()
    assert estimate_pending(conn, client, cfg) == 1
    assert client.calls == 2


def test_failed_estimate_keeps_the_previous_value_and_is_retried(conn) -> None:
    job_id = _seed(conn, "inovex GmbH", 70)
    _lookup(conn)
    cfg = AppConfig()
    estimate_pending(conn, FakeClient(), cfg)
    conn.execute("UPDATE kununu_companies SET fetched_at = '2026-12-20T00:00:00+00:00'")
    conn.commit()
    assert estimate_pending(conn, FakeClient(fail=True), cfg) == 0
    row = conn.execute("SELECT estimate_eur, error FROM salary_estimates WHERE job_id = ?", (job_id,)).fetchone()
    assert row["estimate_eur"] == 72000
    assert row["error"]
    assert pending_estimates(conn, cfg) == [job_id]


def test_estimate_without_kununu_profile_says_so(conn) -> None:
    _seed(conn, "Acme AG", 70)
    conn.execute(
        "INSERT INTO kununu_companies (company_norm, query, fetched_at) VALUES ('acme', 'Acme AG', 't')"
    )
    conn.commit()
    client = FakeClient()
    assert estimate_pending(conn, client, AppConfig()) == 1
    assert "No kununu profile found for this employer." in client.prompts[0]


def test_salary_estimate_requires_ordered_bounds() -> None:
    with pytest.raises(ValidationError):
        SalaryEstimate(estimate_eur=90000, low_eur=65000, high_eur=80000, rationale="x")
