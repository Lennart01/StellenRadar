"""Web UI regression tests (FastAPI TestClient)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stellenradar import db, util
from stellenradar.web.app import create_app


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    # keep .env out of the picture: no LLM, isolated data dir
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("LLM_MODEL", "")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    with TestClient(create_app()) as c:
        yield c


def _conn(client: TestClient) -> sqlite3.Connection:
    from stellenradar.config import Settings

    return db.connect(util.db_path(Settings()))

def _seed_job(conn: sqlite3.Connection, title: str = "Python Entwickler", company: str = "Acme") -> int:
    cur = conn.execute(
        """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm,
                             first_seen_at, last_seen_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            f"fp-{title}-{company}",
            title,
            company,
            title.lower(),
            company.lower(),
            datetime.now(UTC).isoformat(timespec="seconds"),
            datetime.now(UTC).isoformat(timespec="seconds"),
        ),
    )
    conn.commit()
    return cur.lastrowid


def _seed_scored_job(
    conn: sqlite3.Connection,
    title: str,
    *,
    llm_score: int | None = None,
    keyword_score: float | None = None,
    first_posted_at: str | None = None,
    last_seen_at: str = "2026-12-10T18:00:00+00:00",
) -> int:
    cur = conn.execute(
        """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm,
                             first_seen_at, last_seen_at, first_posted_at,
                             keyword_score, llm_score, final_score)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            f"fp-{title}",
            title,
            "Acme",
            title.lower(),
            "acme",
            "2026-12-10T16:00:00+00:00",
            last_seen_at,
            first_posted_at,
            keyword_score,
            llm_score,
            llm_score if llm_score is not None else keyword_score,
        ),
    )
    conn.commit()
    return cur.lastrowid


def test_score_sort_puts_rated_jobs_above_unrated(client: TestClient) -> None:
    conn = _conn(client)
    try:
        _seed_scored_job(conn, "rated-low", llm_score=6, keyword_score=8.0)
        _seed_scored_job(conn, "unrated-high-kw", keyword_score=15.0)
        _seed_scored_job(conn, "rated-high", llm_score=90, keyword_score=12.0)
    finally:
        conn.close()
    resp = client.get("/jobs?sort=score", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    order = [m.group(1) for m in re.finditer(r'href="/jobs/\d+">([^<]*)</a>', resp.text)]
    # rated jobs first (by final score desc), then unrated by keyword score
    assert order == ["rated-high", "rated-low", "unrated-high-kw"]


def test_kununu_score_and_salary_estimate_are_shown(client: TestClient) -> None:
    conn = _conn(client)
    try:
        job_id = _seed_scored_job(conn, "kn-job", llm_score=80)
        conn.execute(
            """INSERT INTO kununu_companies (company_norm, query, slug, country, name, score, reviews, fetched_at)
               VALUES ('acme', 'Acme', 'acme', 'de', 'Acme', 4.2, 10, 't')"""
        )
        conn.execute(
            """INSERT INTO salary_estimates (job_id, estimate_eur, low_eur, high_eur, kununu_role, rationale,
                                             model, prompt_version, kununu_fetched_at, created_at)
               VALUES (?, 72000, 65000, 80000, 'Softwareentwickler:in', 'because', 'm', 1, 't', 't')""",
            (job_id,),
        )
        conn.commit()
    finally:
        conn.close()
    index = client.get("/")
    assert ">4.2</a>" in index.text
    assert "72k €" in index.text
    detail = client.get(f"/jobs/{job_id}")
    assert "72.000 €" in detail.text
    assert "because" in detail.text


def test_newest_sort_uses_posted_date_and_puts_undated_last(client: TestClient) -> None:
    conn = _conn(client)
    try:
        _seed_scored_job(conn, "undated", first_posted_at=None)
        _seed_scored_job(conn, "old", first_posted_at="2026-11-01")
        _seed_scored_job(conn, "newest", first_posted_at="2026-12-10")
        _seed_scored_job(conn, "mid", first_posted_at="2026-12-05")
    finally:
        conn.close()
    resp = client.get("/jobs?sort=newest", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    order = [m.group(1) for m in re.finditer(r'href="/jobs/\d+">([^<]*)</a>', resp.text)]
    assert order == ["newest", "mid", "old", "undated"]


def test_score_sort_is_deterministic_across_pages(client: TestClient) -> None:
    conn = _conn(client)
    try:
        for i in range(60):  # > PAGE_SIZE (50) -> 2 pages, all tied on score
            _seed_scored_job(conn, f"tie {i}", keyword_score=5.0)
    finally:
        conn.close()
    seen: list[str] = []
    for page in (1, 2):
        resp = client.get(f"/jobs?sort=score&page={page}", headers={"HX-Request": "true"})
        assert resp.status_code == 200
        seen += [m.group(1) for m in re.finditer(r'href="/jobs/\d+">([^<]*)</a>', resp.text)]
    assert len(seen) == 60
    assert len(set(seen)) == 60  # no row appears on two pages


def test_stage_missing_job_returns_404(client: TestClient) -> None:
    resp = client.post("/jobs/999/stage", data={"stage": "applied"})
    assert resp.status_code == 404


def test_notes_missing_job_returns_404(client: TestClient) -> None:
    resp = client.post("/jobs/999/notes", data={"notes": "hi"})
    assert resp.status_code == 404


def test_cover_letter_save_missing_job_returns_404(client: TestClient) -> None:
    resp = client.post("/jobs/999/cover-letter/save", data={"cover_letter": "x"})
    assert resp.status_code == 404


def test_stage_valid_job_succeeds(client: TestClient) -> None:
    conn = _conn(client)
    try:
        job_id = _seed_job(conn)
    finally:
        conn.close()
    resp = client.post(f"/jobs/{job_id}/stage", data={"stage": "applied"})
    assert resp.status_code == 200
    conn = _conn(client)
    try:
        row = conn.execute("SELECT stage FROM applications WHERE job_id = ?", (job_id,)).fetchone()
        assert row["stage"] == "applied"
    finally:
        conn.close()


def test_runs_trigger_reports_in_progress(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute(
            "INSERT INTO runs (started_at, status) VALUES (?, 'running')",
            (datetime.now(UTC).isoformat(timespec="seconds"),),
        )
        conn.commit()
    finally:
        conn.close()
    resp = client.post("/runs")
    assert resp.status_code == 200
    assert "already in progress" in resp.text


def test_runs_progress_empty_without_active_run(client: TestClient) -> None:
    resp = client.get("/runs/progress", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert resp.text == ""


def test_runs_progress_shows_active_run_phases(client: TestClient) -> None:
    from stellenradar import progress as prog

    started = datetime.now(UTC).isoformat(timespec="seconds")
    prog.begin(7, started)
    prog.total(7, "fetch", 3)
    prog.add_item(7, "fetch", "arbeitsagentur", prog.DONE, detail="159")
    prog.add_item(7, "fetch", "linkedin", prog.PENDING)
    prog.add_item(7, "fetch", "xing", prog.FAILED, error="flare down")
    prog.set_progress(7, "assess", 23, 50)
    prog.skip(7, "kununu")
    prog.skip(7, "salary")
    prog.skip(7, "notify")
    try:
        resp = client.get("/runs/progress", headers={"HX-Request": "true"})
        assert resp.status_code == 200
        text = resp.text
        assert "Run #7" in text
        assert "arbeitsagentur" in text and "159" in text
        assert "flare down" in text
        assert "23/50" in text
        assert "skipped" in text
        # the first unfinished step is rendered as the running one
        assert 'run-step running' in text
        # no run without HX-Request: the partial is not leaked to full navigations
        assert client.get("/runs/progress").text == ""
    finally:
        prog.finish()


def test_runs_page_polls_the_progress_panel_while_a_run_is_active(client: TestClient) -> None:
    conn = _conn(client)
    try:
        conn.execute(
            "INSERT INTO runs (started_at, status) VALUES (?, 'running')",
            (datetime.now(UTC).isoformat(timespec="seconds"),),
        )
        conn.commit()
    finally:
        conn.close()
    resp = client.get("/runs")
    assert resp.status_code == 200
    assert 'id="run-progress"' in resp.text
    assert "/runs/progress" in resp.text


def test_pagination_links_are_url_encoded(client: TestClient) -> None:
    conn = _conn(client)
    try:
        for i in range(60):  # > PAGE_SIZE (50) -> 2 pages
            _seed_job(conn, title=f"Job {i}", company=f"Company {i}")
    finally:
        conn.close()
    resp = client.get("/jobs", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    # pagination hrefs must carry the (empty) filters URL-encoded, not raw
    assert "q=&" in resp.text
    assert "q=C++" not in resp.text
    # a query that still matches the seeded jobs keeps pagination visible
    resp2 = client.get("/jobs", params={"q": "Job"}, headers={"HX-Request": "true"})
    assert resp2.status_code == 200
    assert "q=Job" in resp2.text
    # a query that still matches the seeded jobs keeps pagination visible
    resp3 = client.get("/jobs", params={"q": "Job", "sort": "newest"}, headers={"HX-Request": "true"})
    assert resp3.status_code == 200
    assert "q=Job" in resp3.text

def _job_detail_ctx(client: TestClient) -> int:
    conn = _conn(client)
    try:
        return _seed_job(conn)
    finally:
        conn.close()


def test_job_detail_actions_swap_the_whole_detail_block(client: TestClient) -> None:
    job_id = _job_detail_ctx(client)
    resp = client.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert 'hx-select="#job-detail"' in resp.text
    assert "job-detail-actions" not in resp.text


def test_hide_returns_the_detail_block_with_the_hidden_chip(client: TestClient) -> None:
    job_id = _job_detail_ctx(client)
    resp = client.post(f"/jobs/{job_id}/hide", headers={"HX-Target": "job-detail", "HX-Request": "true"})
    assert resp.status_code == 200
    assert 'id="job-detail"' in resp.text
    assert ">hidden<" in resp.text


def test_nan_min_score_is_ignored_and_huge_page_is_clamped(client: TestClient) -> None:
    _job_detail_ctx(client)
    resp = client.get("/jobs", params={"min_score": "nan"}, headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert "Python Entwickler" in resp.text
    resp = client.get("/jobs", params={"page": "99999999999999999999"}, headers={"HX-Request": "true"})
    assert resp.status_code == 200


def test_ghost_checkbox_follows_the_last_explicit_choice(client: TestClient) -> None:
    unchecked = client.get("/", params={"show_ghost": "0"})
    assert 'name="show_ghost" value="1" >' in unchecked.text
    checked = client.get("/?show_ghost=1&show_ghost=0")
    assert 'name="show_ghost" value="1" checked>' in checked.text
    default = client.get("/")
    assert 'name="show_ghost" value="1" checked>' in default.text


def test_healthz(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.text == "ok"


def test_schedule_uses_the_configured_timezone(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    (tmp_path / "config.yaml").write_text(
        "schedule: {cron: '0 7 * * *', timezone: America/New_York}\n", encoding="utf-8"
    )
    with TestClient(create_app()) as c:
        trigger = c.app.state.scheduler.get_job("stellenradar-run").trigger
        assert str(trigger.timezone) == "America/New_York"


def test_startup_fails_runs_left_running_by_a_dead_process(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    app = create_app()
    conn = db.connect(tmp_path / "stellenradar.db")
    conn.execute(
        "INSERT INTO runs (started_at, status) VALUES (?, 'running')",
        (datetime.now(UTC).isoformat(timespec="seconds"),),
    )
    conn.commit()
    with TestClient(app):
        row = conn.execute("SELECT status, errors_json FROM runs").fetchone()
    conn.close()
    assert row["status"] == "failed"
    assert "orphaned" in row["errors_json"]


def test_cover_letter_does_not_overwrite_a_saved_letter(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setattr("stellenradar.llm.cover_letter.generate", lambda *a, **k: "generated letter")
    with TestClient(create_app()) as c:
        conn = _conn(c)
        try:
            job_id = _seed_job(conn)
            conn.execute(
                "INSERT INTO applications (job_id, stage, notes, cover_letter, updated_at)"
                " VALUES (?, 'interested', '', 'my saved letter', 'now')",
                (job_id,),
            )
            conn.commit()
        finally:
            conn.close()
        (tmp_path / "profile.yaml").write_text("target_titles: [Python]\n", encoding="utf-8")
        resp = c.post(f"/jobs/{job_id}/cover-letter")
        assert "generated letter" in resp.text
        assert "Not saved" in resp.text
        conn = _conn(c)
        try:
            saved = conn.execute("SELECT cover_letter FROM applications WHERE job_id = ?", (job_id,)).fetchone()[0]
        finally:
            conn.close()
        assert saved == "my saved letter"


def test_startup_rescores_after_an_orphaned_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("LLM_MODEL", "")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    (tmp_path / "profile.yaml").write_text("exclude_title_keywords: [Leitung]\n", encoding="utf-8")
    from stellenradar.config import Settings

    conn = db.connect(util.db_path(Settings()))
    db.migrate(conn)
    job_id = _seed_job(conn, title="Kita-Leitung (w/m/d)")
    conn.execute(
        "INSERT INTO runs (started_at, status) VALUES (?, 'running')",
        (datetime.now(UTC).isoformat(timespec="seconds"),),
    )
    conn.commit()
    with TestClient(create_app()):
        pass
    row = conn.execute("SELECT blocked_reasons, keyword_score FROM jobs WHERE id = ?", (job_id,)).fetchone()
    run = conn.execute("SELECT status FROM runs").fetchone()
    conn.close()
    assert "excluded_title:Leitung" in row["blocked_reasons"]
    assert row["keyword_score"] is not None
    assert run["status"] == "failed"


# --- kununu token ------------------------------------------------------------

HX = {"HX-Request": "true"}
KUNUNU_TOKEN = "11111111-2222-3333-4444-555555555555:AAAA+/=:BBBB+/="


def test_kununu_token_is_verified_then_saved(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("stellenradar.kununu.check_token", lambda token: True)
    resp = client.post("/kununu/token", data={"token": f"a=b; aws-waf-token={KUNUNU_TOKEN}; c=d"}, headers=HX)
    assert resp.status_code == 200
    assert "Token saved and verified." in resp.text
    assert KUNUNU_TOKEN not in resp.text  # never echoed back
    assert json.loads((tmp_path / "kununu_token.json").read_text())["token"] == KUNUNU_TOKEN


def test_kununu_token_rejected_by_kununu_is_not_saved(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("stellenradar.kununu.check_token", lambda token: False)
    resp = client.post("/kununu/token", data={"token": KUNUNU_TOKEN}, headers=HX)
    assert "kununu still challenges this token" in resp.text
    assert not (tmp_path / "kununu_token.json").exists()


def test_kununu_token_garbage_is_not_checked(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    def boom(token):
        raise AssertionError("must not be called")

    monkeypatch.setattr("stellenradar.kununu.check_token", boom)
    resp = client.post("/kununu/token", data={"token": "hello"}, headers=HX)
    assert "No aws-waf-token found" in resp.text
    assert not (tmp_path / "kununu_token.json").exists()


def test_kununu_prompt_answer_releases_the_waiting_run(client: TestClient, monkeypatch) -> None:
    from stellenradar import kununu

    monkeypatch.setattr("stellenradar.kununu.check_token", lambda token: True)
    got: list[str | None] = []
    thread = threading.Thread(target=lambda: got.append(kununu.PROMPT.ask("no kununu token saved", 5)))
    thread.start()
    deadline = time.monotonic() + 5
    while kununu.PROMPT.pending() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        assert client.get("/kununu/prompt").text == ""  # not an HTMX request
        prompt = client.get("/kununu/prompt", headers=HX)
        assert "Skip kununu this run" in prompt.text and "no kununu token saved" in prompt.text
        resp = client.post("/kununu/token", data={"token": KUNUNU_TOKEN}, headers=HX)
        assert "the waiting run continues" in resp.text
    finally:
        kununu.PROMPT.answer(None)
        thread.join(5)
    assert got == [KUNUNU_TOKEN]
    assert client.get("/kununu/prompt", headers=HX).text == ""


def test_kununu_skip_releases_the_waiting_run_without_a_token(client: TestClient) -> None:
    from stellenradar import kununu

    got: list[str | None] = ["unset"]
    thread = threading.Thread(target=lambda: got.__setitem__(0, kununu.PROMPT.ask("r", 5)))
    thread.start()
    deadline = time.monotonic() + 5
    while kununu.PROMPT.pending() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        assert client.post("/kununu/skip", headers=HX).text == ""
    finally:
        kununu.PROMPT.answer(None)
        thread.join(5)
    assert got == [None]


def test_runs_page_shows_the_kununu_token_section(client: TestClient) -> None:
    resp = client.get("/runs")
    assert "No token saved" in resp.text and 'id="kununu-prompt"' in resp.text


def test_run_now_passes_the_selected_stages(client: TestClient, monkeypatch) -> None:
    from stellenradar.web import app as web_app

    kwargs: dict = {}
    called = threading.Event()

    def spy(*_args, **kw) -> None:
        kwargs.update(kw)
        called.set()

    monkeypatch.setattr(web_app, "run_once", spy)
    resp = client.post("/runs", data={"stages": ["", "kununu", "salary", "bogus"]})
    assert resp.status_code == 200
    assert called.wait(5)
    assert kwargs["stages"] == {"kununu", "salary"}


def test_run_now_with_no_stage_selected_starts_nothing(client: TestClient) -> None:
    resp = client.post("/runs", data={"stages": [""]})
    assert resp.status_code == 200
    assert "Select at least one job" in resp.text
    conn = _conn(client)
    try:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
    finally:
        conn.close()


def test_runs_page_offers_one_checkbox_per_stage(client: TestClient) -> None:
    resp = client.get("/runs")
    assert resp.status_code == 200
    for stage in ("fetch", "descriptions", "assess", "kununu", "salary", "notify"):
        assert f'name="stages" value="{stage}"' in resp.text
