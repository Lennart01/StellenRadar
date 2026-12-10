from stellenradar.config import AppConfig
from stellenradar.dedup import upsert_posting
from stellenradar.llm.assess import Assessment
from stellenradar.llm.prompts import ASSESS_PROMPT_VERSION
from stellenradar.matching.score import profile_hash, rescore
from stellenradar.models import Posting, SourceKind
from stellenradar.profile import Profile

PROFILE = Profile(target_titles=["Python Entwickler"])


def _seed(conn, now, description: str) -> int:
    upsert_posting(
        conn,
        Posting(
            source="arbeitsagentur",
            source_kind=SourceKind.api,
            source_id="A1",
            url="https://example.com/A1",
            title="Python Entwickler",
            company="Acme GmbH",
            city="Berlin",
            description=description,
        ),
        now,
    )
    return conn.execute("SELECT id FROM jobs").fetchone()[0]


def test_rated_job_final_score_is_the_llm_score(conn, now):
    job_id = _seed(conn, now, "Python Entwicklung. " * 30)
    conn.execute(
        "INSERT INTO assessments (job_id, profile_hash, prompt_version, model, result_json, created_at)"
        " VALUES (?, ?, ?, 'm', ?, ?)",
        (job_id, profile_hash(PROFILE, ""), ASSESS_PROMPT_VERSION, Assessment(fit_score=80).model_dump_json(), now),
    )
    rescore(conn, PROFILE, "", AppConfig())
    row = conn.execute("SELECT keyword_score, llm_score, final_score FROM jobs").fetchone()
    assert row["llm_score"] == 80
    assert row["keyword_score"] != 80
    assert row["final_score"] == 80


def test_unrated_job_final_score_is_the_keyword_score(conn, now):
    _seed(conn, now, "Python Entwicklung. " * 30)
    rescore(conn, PROFILE, "", AppConfig())
    row = conn.execute("SELECT keyword_score, llm_score, final_score FROM jobs").fetchone()
    assert row["llm_score"] is None
    assert row["final_score"] == row["keyword_score"]
