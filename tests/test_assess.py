
from datetime import datetime
from zoneinfo import ZoneInfo

from stellenradar.config import AppConfig
from stellenradar.dedup import upsert_posting
from stellenradar.llm import assess
from stellenradar.llm.assess import (
    Assessment,
    assess_all,
    assess_pending,
    pending_candidates,
)
from stellenradar.llm.client import LLMOutputError
from stellenradar.models import Posting, SourceKind
from stellenradar.profile import Profile

PROFILE = Profile(target_titles=["Python Entwickler"])


class FakeClient:
    model = "fake"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    def chat_json(self, messages, schema):
        self.calls += 1
        if self.fail:
            raise LLMOutputError("truncated")
        return Assessment(fit_score=70)


def _seed(conn, now, company: str) -> int:
    upsert_posting(
        conn,
        Posting(
            source="arbeitsagentur",
            source_kind=SourceKind.api,
            source_id=company,
            url=f"https://example.com/{company}",
            title="Python Entwickler",
            company=company,
            city="Berlin",
            description="Wir suchen Python Entwickler. " * 20,
        ),
        now,
    )
    return conn.execute("SELECT id FROM jobs WHERE company = ?", (company,)).fetchone()[0]


def test_job_failing_repeatedly_stays_in_the_queue(conn, now):
    """A failed assessment must never strand a job: it is retried every run."""
    job_id = _seed(conn, now, "Acme")
    cfg = AppConfig()
    client = FakeClient(fail=True)
    for _ in range(5):
        assert pending_candidates(conn, PROFILE, "", cfg) == [job_id]
        assess_all(conn, client, PROFILE, "", cfg)
    assert client.calls == 5
    row = conn.execute("SELECT error FROM assessments WHERE job_id = ?", (job_id,)).fetchone()
    assert row["error"] is not None


def test_failed_job_is_assessed_after_the_endpoint_recovers(conn, now):
    """The bug this replaces: after 3 failures the job was never re-queued."""
    job_id = _seed(conn, now, "Acme")
    cfg = AppConfig()
    for _ in range(3):
        assess_all(conn, FakeClient(fail=True), PROFILE, "", cfg)
    assert pending_candidates(conn, PROFILE, "", cfg) == [job_id]
    assert assess_all(conn, FakeClient(), PROFILE, "", cfg) == 1
    row = conn.execute("SELECT error, result_json FROM assessments WHERE job_id = ?", (job_id,)).fetchone()
    assert row["error"] is None
    assert row["result_json"] is not None


def test_zero_cap_makes_no_llm_calls(conn, now):
    _seed(conn, now, "Acme")
    cfg = AppConfig()
    cfg.llm.max_jobs_per_run = 0
    client = FakeClient()
    assert assess_pending(conn, client, PROFILE, "", cfg) == 0
    assert client.calls == 0


def test_null_cap_is_unlimited(conn, now):
    for company in ("Acme", "Beta", "Gamma"):
        _seed(conn, now, company)
    cfg = AppConfig()
    cfg.llm.max_jobs_per_run = None
    assert assess_pending(conn, FakeClient(), PROFILE, "", cfg) == 3


def test_storage_failure_of_one_job_does_not_abort_the_batch(conn, now, monkeypatch):
    first = _seed(conn, now, "Acme")
    second = _seed(conn, now, "Beta")
    real_store = assess._store_assessment

    def flaky_store(conn_, model, job_id, *args):
        if job_id == first:
            raise RuntimeError("disk full")
        return real_store(conn_, model, job_id, *args)

    monkeypatch.setattr(assess, "_store_assessment", flaky_store)
    done: list[tuple[int, bool]] = []
    ok = assess_all(conn, FakeClient(), PROFILE, "", AppConfig(), on_done=lambda j, o: done.append((j, o)))
    assert ok == 1
    assert sorted(done) == sorted([(first, False), (second, True)])
    assert conn.execute("SELECT COUNT(*) FROM assessments WHERE job_id = ?", (second,)).fetchone()[0] == 1


def test_job_without_prompt_still_counts_toward_progress(conn, now, monkeypatch):
    first = _seed(conn, now, "Acme")
    second = _seed(conn, now, "Beta")
    real = assess._messages_for

    def flaky(job, profile, cv_text, cfg):
        if job["id"] == first:
            raise RuntimeError("bad row")
        return real(job, profile, cv_text, cfg)

    monkeypatch.setattr(assess, "_messages_for", flaky)
    done: list[tuple[int, bool]] = []
    assess_all(conn, FakeClient(), PROFILE, "", AppConfig(), on_done=lambda j, o: done.append((j, o)))
    assert sorted(done) == sorted([(first, False), (second, True)])


def test_success_replaces_the_error_row(conn, now):
    job_id = _seed(conn, now, "Acme")
    cfg = AppConfig()
    assess_all(conn, FakeClient(fail=True), PROFILE, "", cfg)
    assess_all(conn, FakeClient(), PROFILE, "", cfg)
    rows = conn.execute("SELECT error, result_json FROM assessments WHERE job_id = ?", (job_id,)).fetchall()
    assert len(rows) == 1
    assert rows[0]["error"] is None
    assert rows[0]["result_json"] is not None


def test_assessment_prompt_contains_todays_date(conn, now):
    job_id = _seed(conn, now, "Acme")
    cfg = AppConfig()
    job = assess._job_row(conn, job_id)
    messages = assess._messages_for(job, PROFILE, "", cfg)
    expected = datetime.now(ZoneInfo(cfg.schedule.timezone)).date().isoformat()
    assert f"Today's date: {expected}" in messages[1]["content"]
