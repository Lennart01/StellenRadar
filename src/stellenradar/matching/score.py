"""Final scoring: the only writer of blocked_reasons / keyword_score / llm_score / final_score."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from ..config import AppConfig
from ..geo import SearchArea
from ..profile import Profile
from . import blockers, bm25

# Every location string of a job's postings ("Karlsruhe; Ettlingen, Baden-Württemberg, Germany").
LOCATIONS_RAW_SQL = (
    "(SELECT group_concat(p.location_raw, '; ') FROM postings p "
    "WHERE p.job_id = j.id AND p.location_raw != '') AS locations_raw"
)


def profile_hash(profile: Profile, cv_text: str) -> str:
    payload = json.dumps(profile.model_dump(mode="json"), sort_keys=True) + cv_text
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def rescore(conn: sqlite3.Connection, profile: Profile, cv_text: str, cfg: AppConfig) -> None:
    """Recompute blocked_reasons, keyword_score, llm_score and final_score for all active jobs."""
    from ..llm.assess import Assessment
    from ..llm.prompts import ASSESS_PROMPT_VERSION

    phash = profile_hash(profile, cv_text)
    jobs = conn.execute(f"SELECT j.*, {LOCATIONS_RAW_SQL} FROM jobs j WHERE j.status = 'active'").fetchall()
    scores = bm25.keyword_scores(jobs, profile)
    area = SearchArea.from_profile(profile)

    for job in jobs:
        kw = scores.get(job["id"], 0.0)

        row = conn.execute(
            """SELECT result_json FROM assessments
               WHERE job_id = ? AND profile_hash = ? AND prompt_version = ? AND error IS NULL""",
            (job["id"], phash, ASSESS_PROMPT_VERSION),
        ).fetchone()
        assessment = None
        llm_score = None
        if row is not None and row["result_json"]:
            try:
                assessment = Assessment.model_validate_json(row["result_json"])
                llm_score = assessment.fit_score
            except ValueError:
                assessment = None

        reasons = blockers.pre_blockers(job, profile, area)
        if assessment is not None:
            reasons += blockers.post_blockers(assessment, profile)
        deduped = list(dict.fromkeys(reasons))

        # The keyword score only orders the LLM queue; a rated job's score is the LLM's.
        final = llm_score if llm_score is not None else kw

        conn.execute(
            """UPDATE jobs SET blocked_reasons = ?, keyword_score = ?, llm_score = ?, final_score = ?
               WHERE id = ?""",
            (json.dumps(deduped), kw, llm_score, final, job["id"]),
        )
    conn.commit()