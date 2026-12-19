"""End-to-end pipeline runs against a mocked Bundesagentur API."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from stellenradar import db, pipeline, util
from stellenradar.config import AppConfig, Settings
from stellenradar.profile import Profile
from stellenradar.sources import arbeitsagentur as ba

FIXTURES = Path(__file__).parent / "fixtures"
PROFILE = Profile(target_titles=["Softwareentwickler"], locations=[{"wo": "München", "umkreis_km": 50}])


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(STELLENRADAR_DATA_DIR=tmp_path, LLM_BASE_URL=None, DISCORD_WEBHOOK_URL=None, _env_file=None)


@pytest.fixture
def cfg() -> AppConfig:
    cfg = AppConfig()
    for name in ("jobspy", "linkedin", "greenhouse", "lever", "personio", "karriere_bw", "stellenanzeigen", "xing"):
        getattr(cfg.sources, name).enabled = False
    cfg.sources.arbeitsagentur.max_pages = 1
    return cfg


def _run_row(settings: Settings, run_id: int):
    conn = util.get_conn(settings)
    try:
        return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    finally:
        conn.close()


@respx.mock
def test_failing_details_stop_after_the_attempt_budget(settings, cfg, monkeypatch):
    monkeypatch.setattr(ba.time, "sleep", lambda *_: None)
    respx.get(ba.SEARCH_URL).mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "ba_search.json").read_text()))
    )
    detail = respx.get(url__startswith=ba.DETAIL_URL).mock(return_value=httpx.Response(404))

    for _ in range(3):
        run_id = pipeline.run_once(settings, cfg, PROFILE, use_llm=False)
        assert _run_row(settings, run_id)["status"] == "ok"
    conn = util.get_conn(settings)
    try:
        attempts = [r[0] for r in conn.execute("SELECT desc_attempts FROM postings")]
    finally:
        conn.close()
    assert attempts and set(attempts) == {3}
    calls_before = detail.call_count
    assert calls_before == 3 * len(attempts)

    pipeline.run_once(settings, cfg, PROFILE, use_llm=False)
    assert detail.call_count == calls_before  # the fourth run asks for no details at all


@respx.mock
def test_confirmed_absence_marks_posting_and_job_gone_after_two_complete_misses(settings, cfg, monkeypatch):
    monkeypatch.setattr(ba.time, "sleep", lambda *_: None)
    full = json.loads((FIXTURES / "ba_search.json").read_text())
    missing_ref = full["ergebnisliste"][0]["referenznummer"]
    calls = {"n": 0}

    def search(request):
        calls["n"] += 1
        items = full["ergebnisliste"] if calls["n"] == 1 else full["ergebnisliste"][1:]
        return httpx.Response(
            200, json=dict(full, ergebnisliste=items, maxErgebnisse=len(items))
        )

    respx.get(ba.SEARCH_URL).mock(side_effect=search)
    respx.get(url__startswith=ba.DETAIL_URL).mock(return_value=httpx.Response(404))

    def snapshot():
        conn = util.get_conn(settings)
        try:
            count = conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0]
            row = conn.execute(
                """SELECT p.status, p.missed_runs, j.status FROM postings p
                   JOIN jobs j ON j.id = p.job_id WHERE p.source_id = ?""",
                (missing_ref,),
            ).fetchone()
            return count, tuple(row)
        finally:
            conn.close()

    first_run = pipeline.run_once(settings, cfg, PROFILE, use_llm=False)
    assert snapshot() == (5, ("active", 0, "active"))
    assert json.loads(_run_row(settings, first_run)["stats_json"])["confirmed_gone"] == 0

    pipeline.run_once(settings, cfg, PROFILE, use_llm=False)
    assert snapshot() == (5, ("active", 1, "active"))

    third_run = pipeline.run_once(settings, cfg, PROFILE, use_llm=False)
    assert snapshot() == (5, ("gone", 2, "gone"))
    stats = json.loads(_run_row(settings, third_run)["stats_json"])
    assert stats["confirmed_gone"] == 1
    assert stats["per_source"]["arbeitsagentur"]["confirmed_gone"] == 1
    assert calls["n"] == 3


@respx.mock
def test_unknown_source_filter_ends_the_run_partial(settings, cfg):
    cfg.sources.arbeitsagentur.enabled = False
    run_id = pipeline.run_once(settings, cfg, PROFILE, only_sources={"nope"}, use_llm=False)
    row = _run_row(settings, run_id)
    assert row["status"] == "partial"
    assert "nope" in json.loads(row["errors_json"])["sources"]


def test_profile_without_searches_fails_the_run_instead_of_crawling_nothing(settings, cfg):
    # a typo'd/empty profile must not run: every source would report "healthy"
    # with zero results and mark_gone would age out the whole DB
    cfg.sources.arbeitsagentur.enabled = False  # no network, must not even be reached
    empty = PROFILE.model_copy(update={"target_titles": []})
    with pytest.raises(pipeline.ProfileMissing, match="no searches"):
        pipeline.run_once(settings, cfg, empty, use_llm=False)
    conn = util.get_conn(settings)
    try:
        row = conn.execute("SELECT status, errors_json FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert row["status"] == "failed"
    assert "no searches" in json.loads(row["errors_json"])["fatal"]


def test_zero_yield_source_is_not_evidence_of_absence(settings, cfg, monkeypatch):
    # a source that ran without error but yielded 0 postings (only reachable with a
    # no-search profile) must not be counted healthy: mark_gone may not ghost its
    # old postings just because this run saw nothing
    from stellenradar.sources import arbeitsagentur as ba_mod

    monkeypatch.setattr(ba_mod.time, "sleep", lambda *_: None)
    respx.get(ba.SEARCH_URL).mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "ba_search.json").read_text()))
    )
    # seed an old posting of arbeitsagentur directly (bypassing the no-search guard)
    from stellenradar.dedup import upsert_posting
    from stellenradar.models import Posting, SourceKind

    conn = util.get_conn(settings)
    try:
        upsert_posting(
            conn,
            Posting(
                source="arbeitsagentur",
                source_kind=SourceKind.api,
                source_id="OLD1",
                url="https://example.com/old1",
                title="Alter Posting",
                company="Alt AG",
                city="München",
            ),
            "2020-01-01T00:00:00+00:00",
        )
        conn.commit()
    finally:
        conn.close()

    class _SilentBA:
        name = "arbeitsagentur"
        kind = ba_mod.SourceKind.api

        def __init__(self):
            self.report = ba_mod.SourceReport()

        def fetch(self, profile):
            return iter(())  # ran cleanly, yielded nothing

        def enrich_descriptions(self, postings):
            pass

    # build_sources resolves the class at call time from the module attribute
    monkeypatch.setattr(ba_mod, "ArbeitsagenturSource", lambda *a, **k: _SilentBA())
    run_id = pipeline.run_once(settings, cfg, PROFILE, use_llm=False)
    conn = util.get_conn(settings)
    try:
        status = conn.execute("SELECT status FROM postings WHERE source_id = 'OLD1'").fetchone()[0]
        row = _run_row(settings, run_id)
        stats = json.loads(row["stats_json"])
    finally:
        conn.close()
    assert status == "active"  # not ghosted: zero yield is not evidence of absence
    assert row["status"] == "ok"  # the run itself stays ok; only the healthy set shrank
    assert any("0 postings yielded" in w for w in stats["per_source"]["arbeitsagentur"]["warnings"])


def test_second_run_while_one_is_active_is_refused(settings, cfg):
    cfg.sources.arbeitsagentur.enabled = False  # no network
    conn = util.get_conn(settings)
    try:
        pipeline.claim_run(conn)
    finally:
        conn.close()
    with pytest.raises(pipeline.RunInProgress):
        pipeline.run_once(settings, cfg, PROFILE, use_llm=False)


@respx.mock
def test_progress_registry_tracks_the_run_and_clears_afterwards(settings, cfg, monkeypatch):
    """run_once publishes phase progress while it runs and clears it in finally."""
    from stellenradar import progress as prog

    monkeypatch.setattr(ba.time, "sleep", lambda *_: None)
    respx.get(ba.SEARCH_URL).mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "ba_search.json").read_text()))
    )
    respx.get(url__startswith=ba.DETAIL_URL).mock(return_value=httpx.Response(404))

    seen: list[prog.RunProgress] = []

    def spy_mark_gone(*args, **kwargs):
        # mid-run: the registry must hold the active run with its phases
        seen.append(prog.active())

    monkeypatch.setattr(pipeline, "mark_gone", spy_mark_gone)
    run_id = pipeline.run_once(settings, cfg, PROFILE, use_llm=False)

    assert prog.active() is None  # cleared after the run
    assert len(seen) == 1
    run = seen[0]
    assert run.run_id == run_id
    fetch = run.steps["fetch"]
    assert fetch.total == 1  # only arbeitsagentur is enabled in this fixture
    assert [item["label"] for item in fetch.items] == ["arbeitsagentur"]
    assert fetch.items[0]["state"] == prog.DONE
    assert run.steps["assess"].state == prog.SKIPPED  # use_llm=False
    assert run.steps["notify"].state == prog.SKIPPED  # no webhook
    # the ghost pass has no denominator: it must never show a fake fraction
    assert run.steps["ghost"].total is None
    assert run.steps["descriptions"].total is None  # no scrapers enabled


@respx.mock
def test_progress_marks_a_failing_source_failed(settings, cfg, monkeypatch):
    from stellenradar import progress as prog

    monkeypatch.setattr(ba.time, "sleep", lambda *_: None)
    respx.get(ba.SEARCH_URL).mock(side_effect=httpx.ConnectError("network down"))
    seen: list[prog.RunProgress] = []
    monkeypatch.setattr(pipeline, "mark_gone", lambda *a, **k: seen.append(prog.active()))
    pipeline.run_once(settings, cfg, PROFILE, use_llm=False)

    assert prog.active() is None
    assert len(seen) == 1
    item = seen[0].steps["fetch"].items[0]
    assert item["state"] == prog.FAILED
    assert "network down" in item["error"]


def test_fatal_error_marks_the_run_failed_and_keeps_the_reason(settings, cfg, monkeypatch):
    def boom(*_a, **_k):
        raise KeyboardInterrupt

    cfg.sources.arbeitsagentur.enabled = False  # no network
    monkeypatch.setattr(pipeline, "rescore", boom)
    with pytest.raises(KeyboardInterrupt):
        pipeline.run_once(settings, cfg, PROFILE, use_llm=False)
    conn = db.connect(util.db_path(settings))
    try:
        row = conn.execute("SELECT status, errors_json FROM runs").fetchone()
    finally:
        conn.close()
    assert row["status"] == "failed"
    assert "KeyboardInterrupt" in json.loads(row["errors_json"])["fatal"]


@respx.mock
def test_jobs_are_blocked_even_if_the_run_dies_after_ingest(settings, cfg, monkeypatch):
    monkeypatch.setattr(ba.time, "sleep", lambda *_: None)
    respx.get(ba.SEARCH_URL).mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "ba_search.json").read_text()))
    )
    respx.get(url__startswith=ba.DETAIL_URL).mock(return_value=httpx.Response(404))
    profile = PROFILE.model_copy(update={"exclude_title_keywords": ["Qt"]})
    monkeypatch.setattr(pipeline, "mark_gone", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"):
        pipeline.run_once(settings, cfg, profile, use_llm=False)

    conn = db.connect(util.db_path(settings))
    try:
        rows = conn.execute("SELECT title, blocked_reasons, keyword_score FROM jobs").fetchall()
    finally:
        conn.close()
    assert rows
    qt = [r for r in rows if r["title"] == "Softwareentwickler Qt/C++ (m/w/d)"]
    assert len(qt) == 1
    assert "excluded_title:Qt" in qt[0]["blocked_reasons"]
    assert all(r["keyword_score"] is not None for r in rows)


@respx.mock  # no routes: any HTTP call fails the test
def test_kununu_only_run_touches_nothing_else(settings, cfg, monkeypatch):
    from stellenradar import kununu
    from stellenradar import progress as prog

    cfg.kununu.enabled = True
    seen_states: dict[str, str] = {}
    calls: list[int] = []

    def fake_enrich(*_args, **_kwargs):
        calls.append(1)
        return kununu.KununuReport()

    real_finish = prog.finish

    def capture_then_finish() -> None:
        if prog.active() is not None:  # claim_run also calls finish(), before the run begins
            seen_states.update({name: step.state for name, step in prog.active().steps.items()})
        real_finish()

    monkeypatch.setattr(prog, "finish", capture_then_finish)

    def forbidden_mark_gone(*_args, **_kwargs):
        raise AssertionError("the ghost pass must not run without the fetch stage")

    monkeypatch.setattr(kununu, "enrich_companies", fake_enrich)
    monkeypatch.setattr(pipeline, "mark_gone", forbidden_mark_gone)

    run_id = pipeline.run_once(settings, cfg, PROFILE, stages={"kununu"}, use_llm=False)

    row = _run_row(settings, run_id)
    assert len(calls) == 1
    assert row["status"] == "ok"
    assert json.loads(row["stats_json"])["stages"] == "kununu"
    for name in ("fetch", "descriptions", "ghost", "assess", "salary", "notify"):
        assert seen_states[name] == prog.SKIPPED, name


def test_salary_only_run_skips_kununu(settings, cfg, monkeypatch):
    from stellenradar import kununu
    from stellenradar.llm import client as llm_client
    from stellenradar.llm import salary

    settings = settings.model_copy(update={"LLM_BASE_URL": "http://x", "LLM_MODEL": "m"})
    cfg.kununu.enabled = True
    cfg.llm.enabled = True

    class DummyClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

    def forbidden_enrich(*_args, **_kwargs):
        raise AssertionError("kununu must not run in a salary-only run")

    calls: list[int] = []

    def fake_estimate(*_args, **_kwargs) -> int:
        calls.append(1)
        return 3

    monkeypatch.setattr(llm_client, "LLMClient", DummyClient)
    monkeypatch.setattr(kununu, "enrich_companies", forbidden_enrich)
    monkeypatch.setattr(salary, "estimate_pending", fake_estimate)

    run_id = pipeline.run_once(settings, cfg, PROFILE, stages={"salary"})

    row = _run_row(settings, run_id)
    assert len(calls) == 1
    assert row["status"] == "ok"
    assert json.loads(row["stats_json"])["salary_estimated"] == 3


def test_explicitly_selected_unavailable_stage_ends_partial(settings, cfg):
    cfg.kununu.enabled = True
    run_id = pipeline.run_once(settings, cfg, PROFILE, stages={"salary"}, use_llm=False)
    row = _run_row(settings, run_id)
    assert row["status"] == "partial"
    assert "salary" in json.loads(row["errors_json"])
