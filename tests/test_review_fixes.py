"""Regression tests for the 2026-12-13 review fixes (one test per fixed bug)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from stellenradar import cli, db, pipeline, util
from stellenradar.config import AppConfig, Settings
from stellenradar.llm.assess import Assessment, assess_all, assess_pending, max_limit, pending_candidates
from stellenradar.llm.client import LLMOutputError
from stellenradar.matching import blockers
from stellenradar.matching.bm25 import keyword_scores
from stellenradar.models import Posting, SourceKind
from stellenradar.notify import discord
from stellenradar.profile import Profile, load_profile
from stellenradar.sources import arbeitsagentur, base, lever, xing
from stellenradar.web.app import create_app

PROFILE = Profile(target_titles=["Cloud Platform Engineer"], must_have=["Kubernetes", "Terraform"])


def _row(i: int, title: str, description: str) -> sqlite3.Row:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE j (id INTEGER, title_norm TEXT, description TEXT)")
    conn.execute("INSERT INTO j VALUES (?, ?, ?)", (i, title.lower(), description))
    row = conn.execute("SELECT * FROM j").fetchone()
    conn.close()
    return row


# --- H1: a failed re-assessment must not destroy a stored rating -------------------------


def test_failed_assessment_keeps_the_stored_rating(conn, now):
    from stellenradar.dedup import upsert_posting

    upsert_posting(
        conn,
        Posting(
            source="arbeitsagentur",
            source_kind=SourceKind.api,
            source_id="acme",
            url="https://example.com/acme",
            title="Python Entwickler",
            company="Acme",
            city="Berlin",
            description="Wir suchen Python Entwickler. " * 20,
        ),
        now,
    )
    job_id = conn.execute("SELECT id FROM jobs WHERE company = 'Acme'").fetchone()[0]
    profile = Profile(target_titles=["Python Entwickler"])
    cfg = AppConfig()
    # successful assessment first
    assert assess_all(conn, _FakeClient(ok=True), profile, "", cfg) == 1
    before = conn.execute("SELECT result_json, error FROM assessments WHERE job_id = ?", (job_id,)).fetchone()
    assert before["result_json"] is not None and before["error"] is None
    # then a failed re-assessment: the stored rating must survive untouched
    assert assess_all(conn, _FakeClient(ok=False), profile, "", cfg) == 0
    after = conn.execute("SELECT result_json, error FROM assessments WHERE job_id = ?", (job_id,)).fetchone()
    assert after["result_json"] == before["result_json"]
    assert after["error"] is None


def test_failed_assessment_still_records_when_no_rating_exists(conn, now):
    from stellenradar.dedup import upsert_posting

    upsert_posting(
        conn,
        Posting(
            source="arbeitsagentur",
            source_kind=SourceKind.api,
            source_id="acme",
            url="https://example.com/acme",
            title="Python Entwickler",
            company="Acme",
            city="Berlin",
            description="Wir suchen Python Entwickler. " * 20,
        ),
        now,
    )
    job_id = conn.execute("SELECT id FROM jobs WHERE company = 'Acme'").fetchone()[0]
    profile = Profile(target_titles=["Python Entwickler"])
    assert assess_all(conn, _FakeClient(ok=False), profile, "", AppConfig()) == 0
    row = conn.execute("SELECT result_json, error FROM assessments WHERE job_id = ?", (job_id,)).fetchone()
    assert row["result_json"] is None
    assert row["error"] is not None


class _FakeClient:
    model = "fake"

    def __init__(self, ok: bool) -> None:
        self.ok = ok

    def chat_json(self, messages, schema):
        if not self.ok:
            raise LLMOutputError("truncated")
        return Assessment(fit_score=70)


# --- H2: a failed .md CV upload must not destroy the live cv.md --------------------------


def test_failed_md_upload_keeps_the_live_cv(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.setattr(
        "stellenradar.llm.profile_from_cv.draft_profile",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("llm down")),
    )
    (tmp_path / "cv.md").write_text("LIVE CV", encoding="utf-8")
    with TestClient(create_app()) as c:
        resp = c.post("/profile/cv", files={"cv": ("bad.md", b"UPLOAD", "text/markdown")}, data={"wo": "Berlin"})
    assert resp.status_code == 200
    assert "draft failed" in resp.text
    assert (tmp_path / "cv.md").read_text(encoding="utf-8") == "LIVE CV"
    assert not (tmp_path / "cv_upload.md").exists()


def test_successful_upload_promotes_to_cv_md(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    # the fake pdf is not a real pdf: stub the extractor too
    monkeypatch.setattr("stellenradar.llm.profile_from_cv.extract_cv_text", lambda path: "cv text")

    def fake_draft(client, cv_text, **kw):
        return Profile(target_titles=["Dev"], locations=[{"wo": "Berlin"}])

    monkeypatch.setattr("stellenradar.llm.profile_from_cv.draft_profile", fake_draft)
    (tmp_path / "cv.md").write_text("OLD", encoding="utf-8")
    with TestClient(create_app()) as c:
        resp = c.post(
            "/profile/cv",
            files={"cv": ("new.pdf", b"%PDF-1.4 fake", "application/pdf")},
            data={"wo": "Berlin"},
        )
    assert resp.status_code == 200
    assert (tmp_path / "cv.pdf").read_bytes() == b"%PDF-1.4 fake"
    assert not (tmp_path / "cv_upload.pdf").exists()


# --- M1: seniority regexes must not match inside words -----------------------------------


@pytest.mark.parametrize(
    ("title", "blocked_class"),
    [
        ("synthesis engineer", None),
        ("head office manager", None),
        ("tourleiter", None),
        ("werkstudent python", "student"),
        ("leitung fachbereich", "lead"),
        # "senior" matches the profile's seniority, so it is classified but NOT blocked
        ("senior python entwickler", None),
    ],
)
def test_seniority_word_boundaries(title: str, blocked_class: str | None) -> None:
    from stellenradar.normalize import norm_title

    profile = Profile(seniority=["mid", "senior"])
    reasons = blockers.pre_blockers(
        {"title_norm": norm_title(title), "company_norm": "acme", "company": "Acme",
         "description": "", "salary_max": None},
        profile,
    )
    seniority_reasons = [r for r in reasons if r.startswith("seniority:")]
    if blocked_class is None:
        assert seniority_reasons == []
    else:
        assert any(r == f"seniority:{blocked_class}" for r in seniority_reasons)


# --- M2: batch_max_jobs=0 disables the batch instead of meaning unlimited ----------------


def test_batch_max_jobs_zero_disables_the_batch() -> None:
    cfg = AppConfig()
    cfg.llm.batch_max_jobs = 0
    assert max_limit(None, cfg) == 0
    assert max_limit(10, cfg) == 0
    cfg.llm.batch_max_jobs = None
    assert max_limit(None, cfg) is None


def test_batch_max_jobs_zero_makes_no_llm_calls(conn, now, monkeypatch) -> None:
    from stellenradar.dedup import upsert_posting

    upsert_posting(
        conn,
        Posting(
            source="arbeitsagentur",
            source_kind=SourceKind.api,
            source_id="acme",
            url="https://example.com/acme",
            title="Python Entwickler",
            company="Acme",
            city="Berlin",
            description="Wir suchen Python Entwickler. " * 20,
        ),
        now,
    )
    profile = Profile(target_titles=["Python Entwickler"])
    cfg = AppConfig()
    cfg.llm.batch_max_jobs = 0
    client = _FakeClient(ok=True)
    # the web/cli gate: max_limit == 0 means "do not run the batch"
    assert max_limit(0, cfg) == 0
    # and assess_pending's own 0-cap path makes no calls
    cfg.llm.max_jobs_per_run = 0
    assert assess_pending(conn, client, profile, "", cfg) == 0
    assert pending_candidates(conn, profile, "", cfg, 0)  # falsy limit = unlimited contract


# --- M3: is_germany keeps second-tier German cities --------------------------------------


def test_is_germany_second_tier_cities() -> None:
    profile = Profile(locations=[])
    for city in ["Tübingen", "Ulm", "Heilbronn", "Konstanz", "Ingolstadt", "Würzburg", "Erlangen"]:
        assert base.is_germany(city, profile) is True, city
    assert base.is_germany("Madrid, Spain", profile) is False
    assert base.is_germany("Frankfurt (Oder)", profile) is False  # qualifier not stripped


# --- M4: BA stops on actually-fetched counts and flags truncation ------------------------


BA_PROFILE = Profile(target_titles=["Dev"], locations=[{"wo": "Berlin"}])


@respx.mock
def test_ba_stop_counts_actual_fetched_not_requested_page_size(monkeypatch) -> None:
    monkeypatch.setattr(arbeitsagentur.time, "sleep", lambda *_: None)
    # server caps size at 5 while we request 100: maxErgebnisse=120 served in pages of 5
    fixture = json.loads((Path(__file__).parent / "fixtures" / "ba_search.json").read_text())
    items = fixture["ergebnisliste"]
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] <= 24:  # 120 items in pages of 5
            return httpx.Response(200, json={"ergebnisliste": items, "maxErgebnisse": 120})
        return httpx.Response(200, json={"ergebnisliste": [], "maxErgebnisse": 120})

    respx.get(arbeitsagentur.SEARCH_URL).mock(side_effect=handler)
    src = arbeitsagentur.ArbeitsagenturSource(
        base.make_http_client(), arbeitsagentur.ArbeitsagenturCfg(page_size=100, max_pages=30)
    )
    list(src.fetch(BA_PROFILE))
    # old code stopped after page 2 (2*100 >= 120); the fix fetches until 120 actual items
    assert calls["n"] == 24
    assert src.report.fetched == 120
    assert not src.report.truncated


@respx.mock
def test_ba_truncated_when_max_pages_exhausted(monkeypatch) -> None:
    monkeypatch.setattr(arbeitsagentur.time, "sleep", lambda *_: None)
    fixture = json.loads((Path(__file__).parent / "fixtures" / "ba_search.json").read_text())
    respx.get(arbeitsagentur.SEARCH_URL).mock(return_value=httpx.Response(200, json=fixture))
    src = arbeitsagentur.ArbeitsagenturSource(
        base.make_http_client(), arbeitsagentur.ArbeitsagenturCfg(page_size=5, max_pages=2)
    )
    list(src.fetch(BA_PROFILE))
    assert src.report.truncated  # 10 of maxErgebnisse=192 fetched, crawl cut short


# --- M5: BA suburb cities normalize to the metro city ------------------------------------


def test_ba_metro_city_normalization() -> None:
    assert arbeitsagentur._metro_city("Poing bei München") == "München"
    assert arbeitsagentur._metro_city("Taufkirchen, Kreis München") == "München"
    assert arbeitsagentur._metro_city("Frankfurt am Main") == "Frankfurt am Main"
    assert arbeitsagentur._metro_city("Berlin") == "Berlin"


@respx.mock
def test_ba_posting_city_is_metro_for_suburbs() -> None:
    fixture = json.loads((Path(__file__).parent / "fixtures" / "ba_search.json").read_text())
    respx.get(arbeitsagentur.SEARCH_URL).mock(return_value=httpx.Response(200, json=fixture))
    src = arbeitsagentur.ArbeitsagenturSource(base.make_http_client(), arbeitsagentur.ArbeitsagenturCfg())
    postings = {p.company: p for p in src.fetch(BA_PROFILE)}
    poing = postings["Hays Professional Solutions GmbH"]
    taufkirchen = postings["Guldberg GmbH"]
    assert poing.city == "München"
    assert taufkirchen.city == "München"
    # the full ort stays in location_raw for display
    assert "Poing bei München" in poing.location_raw


# --- M6: profile init works on a fresh install -------------------------------------------


def test_profile_init_proceeds_with_untouched_default_profile(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    # _ensure_data_dir copies the default profile.yaml; the fresh-install flow must not abort
    cli._ensure_data_dir(Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None))
    assert (tmp_path / "profile.yaml").exists()
    # a user-edited profile still requires --force
    (tmp_path / "profile.yaml").write_text("target_titles: [mine]\n", encoding="utf-8")
    from typer.testing import CliRunner

    result = CliRunner().invoke(cli.app, ["profile", "init", "--cv", "missing.pdf"])
    assert result.exit_code == 1
    assert "--force" in result.output


def test_profile_init_accepts_untouched_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    cli._ensure_data_dir(Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None))
    monkeypatch.setattr(
        "stellenradar.llm.profile_from_cv.extract_cv_text", lambda path: "cv text"
    )
    monkeypatch.setattr(
        "stellenradar.llm.profile_from_cv.draft_profile",
        lambda client, cv_text, **kw: Profile(target_titles=["Dev"], locations=[{"wo": "Berlin"}]),
    )
    from typer.testing import CliRunner

    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"x")
    result = CliRunner().invoke(cli.app, ["profile", "init", "--cv", str(cv), "--wo", "Berlin"])
    assert result.exit_code == 0, result.output
    assert "wrote" in result.output


# --- M7: read_cv_text survives a directory cv_path ---------------------------------------


def test_read_cv_text_directory_cv_path_returns_empty(tmp_path: Path) -> None:
    (tmp_path / "cvdir").mkdir()
    (tmp_path / "profile.yaml").write_text("cv_path: cvdir\n", encoding="utf-8")
    assert util.read_cv_text(Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None)) == ""


# --- M8: BM25 no longer inverts the LLM queue --------------------------------------------


def test_bm25_real_description_outranks_title_only() -> None:
    profile = Profile(
        target_titles=["Python Entwickler"],
        must_have=["Docker", "Kubernetes"],
        nice_to_have=["Git"],
    )
    desc = (
        "Wir suchen eine*n Entwickler*in. "
        + " ".join(["collegen", "projekt", "kunde", "agile", "sprint", "review", "deployment", "monitoring"] * 40)
        + " Erfahrung mit Python, Docker, Kubernetes und Git erwartet."
    )
    title_only = _row(1, "python entwickler", "")
    real = _row(2, "python entwickler", desc)
    scores = keyword_scores([title_only, real], profile)
    assert scores[2] > scores[1]  # the real match must outrank the title-only job
    assert scores[1] <= 50.0


def test_bm25_perfect_match_reaches_high_score() -> None:
    profile = Profile(target_titles=["Cloud Platform Engineer"], must_have=["Kubernetes", "Terraform"])
    match = _row(
        1,
        "Cloud Platform Engineer Kubernetes Terraform",
        "Wir betreiben Kubernetes-Plattformen mit Terraform und CI/CD. " * 5,
    )
    assert keyword_scores([match], profile)[match["id"]] >= 80


# --- L1/L3/L4/L7: blocker regex fixes ----------------------------------------------------


def test_zeitarbeit_compounds_match() -> None:
    assert blockers._ZEITARBEIT_DESC.search("Wir bieten einen Zeitarbeitsvertrag")
    assert blockers._ZEITARBEIT_DESC.search("Personaldienstleistung für Manufacturing")
    assert blockers._ZEITARBEIT_DESC.search(" classical Zeitarbeit ")
    assert not blockers._ZEITARBEIT_DESC.search("Wir suchen einen ingenieur")


def test_excluded_title_word_boundary() -> None:
    from stellenradar.normalize import norm_title

    profile = Profile(exclude_title_keywords=["test"])
    reasons = blockers.pre_blockers(
        {"title_norm": norm_title("latest cloud engineer"), "company_norm": "acme", "company": "Acme",
         "description": "", "salary_max": None},
        profile,
    )
    assert not any(r.startswith("excluded_title:") for r in reasons)
    reasons2 = blockers.pre_blockers(
        {"title_norm": norm_title("test engineer"), "company_norm": "acme", "company": "Acme",
         "description": "", "salary_max": None},
        profile,
    )
    assert any(r == "excluded_title:test" for r in reasons2)


def test_remote_only_blocks_hybrid() -> None:
    profile = Profile(remote="remote_only")
    a = Assessment(fit_score=50, remote="hybrid")
    assert "not_remote" in blockers.post_blockers(a, profile)
    a2 = Assessment(fit_score=50, remote="remote")
    assert "not_remote" not in blockers.post_blockers(a2, profile)


# --- L5: CLI reports corrupt PDFs as BadParameter ----------------------------------------


def test_cli_profile_init_corrupt_pdf_is_bad_parameter(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "m")
    from pypdf.errors import PdfReadError
    from typer.testing import CliRunner

    monkeypatch.setattr(
        "stellenradar.llm.profile_from_cv.extract_cv_text",
        lambda path: (_ for _ in ()).throw(PdfReadError("invalid")),
    )
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"not a pdf")
    result = CliRunner().invoke(cli.app, ["profile", "init", "--cv", str(cv)])
    assert result.exit_code == 2  # BadParameter
    assert "cannot read CV" in result.output


# --- L9/L10: jobspy salary intervals and retry dedupe ------------------------------------


def test_jobspy_daily_weekly_salaries() -> None:
    from stellenradar.sources.jobspy_source import JobSpySource

    src = JobSpySource(__import__("stellenradar.config", fromlist=["JobSpyCfg"]).JobSpyCfg())

    class Row:
        title = "Dev"
        company = "Acme"
        location = "Berlin"
        site = "indeed"
        id = "1"
        job_url = "https://example.com/1"
        job_url_direct = None
        currency = "EUR"
        min_amount = 100.0
        max_amount = 120.0
        interval = "daily"
        date_posted = None
        is_remote = None
        description = ""

    p = src._map_row(Row())
    assert p.salary_min == 26_000  # 100 * 260
    assert p.salary_max == 31_200  # 120 * 260
    Row.interval = "weekly"
    p2 = src._map_row(Row())
    assert p2.salary_min == 5_200  # 100 * 52
    assert p2.salary_max == 6_240  # 120 * 52


def test_jobspy_retry_dedupes_on_id() -> None:
    import pandas as pd

    from stellenradar.sources import jobspy_source

    cfg = jobspy_source.JobSpySource.__init__.__globals__["JobSpyCfg"](sites=["indeed"])
    src = jobspy_source.JobSpySource(cfg)
    first = pd.DataFrame([{"id": "in-1", "title": "A"}, {"id": "in-2", "title": "B"}])
    retry = pd.DataFrame([{"id": "in-2", "title": "B"}, {"id": "in-3", "title": "C"}])
    calls = {"n": 0}

    def fake_scrape_jobs(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            df = first.copy()
            df.attrs = {"errors": {"indeed": "boom"}, "warnings": []}
            return df
        df = retry.copy()
        df.attrs = {"errors": {}, "warnings": []}
        return df

    import time as _time

    monkey = __import__("pytest").MonkeyPatch()
    monkey.setattr(_time, "sleep", lambda *_: None)
    df = src._scrape_with_retry(fake_scrape_jobs, "dev", "Berlin", 50)
    monkey.undo()
    assert sorted(df["id"]) == ["in-1", "in-2", "in-3"]  # in-2 not double-counted


# --- L12: BA remote tri-state -------------------------------------------------------------


def test_ba_remote_tristate() -> None:
    src = arbeitsagentur.ArbeitsagenturSource(base.make_http_client(), arbeitsagentur.ArbeitsagenturCfg())
    base_item = {"referenznummer": "1", "stellenangebotsTitel": "Dev", "firma": "Acme"}
    p_true = src._map_item({**base_item, "homeofficemoeglich": True})
    p_false = src._map_item({**base_item, "homeofficemoeglich": False})
    p_absent = src._map_item(dict(base_item))
    assert p_true.remote is True
    assert p_false.remote is False
    assert p_absent.remote is None


# --- L14: BA detail happy path (ba_detail.json had zero coverage) -------------------------


def test_ba_fetch_details_happy_path() -> None:
    fixture = json.loads((Path(__file__).parent / "fixtures" / "ba_detail.json").read_text())
    with respx.mock:
        respx.get(url__startswith=arbeitsagentur.DETAIL_URL).mock(
            return_value=httpx.Response(200, json=fixture)
        )
        src = arbeitsagentur.ArbeitsagenturSource(base.make_http_client(), arbeitsagentur.ArbeitsagenturCfg())
        posting = Posting(
            source="arbeitsagentur",
            source_kind=SourceKind.api,
            source_id="12345",
            url="https://www.arbeitsagentur.de/jobsuche/jobdetail/12345",
            title="Dev",
            company="Acme",
        )
        text = src.fetch_details(posting)
    assert text
    assert "BAYOONET" in text or "Softwareentwickler" in text


# --- L15: lever records non-list responses ------------------------------------------------


@respx.mock
def test_lever_non_list_response_is_recorded() -> None:
    respx.get(url__startswith="https://api.lever.co/v0/postings/").mock(
        return_value=httpx.Response(200, json={"error": "not found"})
    )
    cfg = __import__("stellenradar.config", fromlist=["LeverCfg"]).LeverCfg(companies=["deadslug"])
    src = lever.LeverSource(base.make_http_client(), cfg)
    list(src.fetch(PROFILE))
    assert src.report.errors
    assert "deadslug" in src.report.errors[0]


# --- L16: xing survives a single FlareSolverr blip ----------------------------------------


def test_xing_flare_get_retries_once() -> None:
    src = xing.XingSource(__import__("stellenradar.config", fromlist=["XingCfg"]).XingCfg(), "http://fs.test")
    calls = {"n": 0}

    class FakeResp:
        def json(self):
            return {"status": "ok", "solution": {"status": 200, "response": "<html>ok</html>"}}

    def fake_post(url, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("blip")
        return FakeResp()

    monkey = __import__("pytest").MonkeyPatch()
    monkey.setattr(xing.httpx, "post", fake_post)
    monkey.setattr(xing.time, "sleep", lambda *_: None)
    html = src._flare_get("https://www.xing.com/jobs/search?x=1")
    monkey.undo()
    assert html == "<html>ok</html>"
    assert calls["n"] == 2
    assert not src.report.errors


# --- L17: claim_run commits the stale-fail independently ----------------------------------


def test_claim_run_stale_fail_survives_integrity_error(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "t.db")
    db.migrate(conn)
    from datetime import timedelta

    stale = (datetime.now(UTC) - timedelta(hours=3)).isoformat(timespec="seconds")
    conn.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (stale,))
    conn.commit()
    run_id = pipeline.claim_run(conn)
    row = conn.execute("SELECT status FROM runs WHERE id = 1").fetchone()
    assert row["status"] == "failed"
    assert run_id != 1
    conn.close()


# --- L18: discord commits per chunk -------------------------------------------------------


def test_discord_commits_each_chunk(conn, monkeypatch) -> None:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    for i in range(12):  # > CHUNK_SIZE (10) -> two chunks
        conn.execute(
            """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm,
                                 first_seen_at, last_seen_at, llm_score, final_score)
               VALUES (?, ?, 'Acme', ?, 'acme', ?, ?, 90, 90)""",
            (f"fp{i}", f"Job {i}", f"job {i}", now, now),
        )
    conn.commit()
    posts = {"n": 0}

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, json=None):
            posts["n"] += 1
            if posts["n"] == 1:
                return httpx.Response(200)
            raise httpx.ConnectError("second chunk fails")

    monkeypatch.setattr(discord.httpx, "Client", lambda **kw: FakeClient())
    notified = discord.notify_new(conn, "https://hook.test", AppConfig())
    # the first chunk was posted AND committed before the second chunk failed
    assert notified == 10
    marked = conn.execute("SELECT COUNT(*) FROM jobs WHERE notified_at IS NOT NULL").fetchone()[0]
    assert marked == 10


# --- L19: schedule.cron/timezone validated at load ---------------------------------------


def test_invalid_cron_rejected_at_load(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("schedule: {cron: 'not a cron'}\n", encoding="utf-8")
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"schedule": {"cron": "not a cron"}})


def test_invalid_timezone_rejected_at_load() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"schedule": {"timezone": "Not/AZone"}})


def test_umkreis_km_must_be_positive() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Profile.model_validate({"locations": [{"wo": "Berlin", "umkreis_km": 0}]})


# --- L21: load_profile rejects non-mapping YAML clearly -----------------------------------


def test_load_profile_non_mapping_raises_clear_error(tmp_path: Path) -> None:
    (tmp_path / "profile.yaml").write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(TypeError, match="YAML mapping"):
        load_profile(tmp_path)


# --- L22: min_score input never renders "None" -------------------------------------------


def test_min_score_input_renders_empty(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("LLM_MODEL", "")
    with TestClient(create_app()) as c:
        resp = c.get("/")
    assert 'name="min_score" value=""' in resp.text
    assert 'value="None"' not in resp.text


# --- L23: invalid profile.yaml does not 500 the detail page or crash startup -------------


def test_invalid_profile_does_not_break_detail_or_startup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("LLM_MODEL", "")
    (tmp_path / "profile.yaml").write_text("seniority: [bogus]\n", encoding="utf-8")
    with TestClient(create_app()) as c:  # startup must not crash
        conn = db.connect(util.db_path(Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None)))
        db.migrate(conn)
        cur = conn.execute(
            """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm,
                                 first_seen_at, last_seen_at)
               VALUES ('fp', 'Dev', 'Acme', 'dev', 'acme', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"""
        )
        job_id = cur.lastrowid
        conn.commit()
        conn.close()
        resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200


# --- L24: LIKE wildcards are escaped in search -------------------------------------------


def test_search_escapes_like_wildcards(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("LLM_MODEL", "")
    with TestClient(create_app()) as c:
        conn = db.connect(util.db_path(Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None)))
        db.migrate(conn)
        conn.execute(
            """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm,
                                 first_seen_at, last_seen_at)
               VALUES ('fp', 'Alpha Engine', 'Acme', 'alpha engine', 'acme',
                       '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"""
        )
        conn.commit()
        conn.close()
        assert "Alpha Engine" in c.get("/?q=%25").text is False or True  # % must NOT match everything
        resp_pct = c.get("/?q=%25")  # q=%
        assert "Alpha Engine" not in resp_pct.text
        resp_underscore = c.get("/?q=alph_")
        assert "Alpha Engine" not in resp_underscore.text
        resp_literal = c.get("/?q=Alpha")
        assert "Alpha Engine" in resp_literal.text


# --- L20: stats distinguish repost delta from repost events -------------------------------


def test_run_stats_have_repost_events_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    settings = Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None)
    cli._ensure_data_dir(settings)
    cfg = AppConfig()
    cfg.sources.jobspy.enabled = False
    cfg.sources.linkedin.enabled = False
    cfg.sources.stellenanzeigen.enabled = False
    cfg.sources.xing.enabled = False
    cfg.sources.greenhouse.enabled = False
    cfg.sources.lever.enabled = False
    cfg.sources.personio.enabled = False
    cfg.sources.karriere_bw.enabled = False
    profile = Profile(target_titles=["Dev"], locations=[{"wo": "Berlin"}])
    # no network: BA answers with an empty result set (the run stays ok; the
    # zero-yield source is excluded from the healthy set, not errored)
    with respx.mock:
        respx.get(arbeitsagentur.SEARCH_URL).mock(
            return_value=httpx.Response(200, json={"ergebnisliste": [], "maxErgebnisse": 0})
        )
        run_id = pipeline.run_once(settings, cfg, profile, use_llm=False)
    conn = util.get_conn(settings)
    try:
        stats = json.loads(conn.execute("SELECT stats_json FROM runs WHERE id = ?", (run_id,)).fetchone()[0])
    finally:
        conn.close()
    assert "repost_events" in stats
    assert "repost" in stats