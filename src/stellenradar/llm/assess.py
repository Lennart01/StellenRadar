"""LLM assessment: extraction + fit score in one call per job."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Literal

import openai
from pydantic import BaseModel, ConfigDict, Field

from ..config import AppConfig
from ..matching.score import profile_hash, rescore
from ..models import MIN_DESCRIPTION_CHARS
from ..profile import Profile
from ..util import utcnow
from . import prompts
from .client import LLMClient, LLMOutputError

log = logging.getLogger(__name__)

LanguageRequired = Literal["none", "A1", "A2", "B1", "B2", "C1", "C2", "native", "unknown"]


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seniority: Literal["student", "junior", "mid", "senior", "lead", "unknown"] = "unknown"
    remote: Literal["onsite", "hybrid", "remote", "unknown"] = "unknown"
    remote_days_per_week: int | None = None
    salary_min_eur: int | None = None
    salary_max_eur: int | None = None
    tech_stack: list[str] = Field(default_factory=list)
    german_level_required: LanguageRequired = "unknown"
    english_level_required: LanguageRequired = "unknown"
    is_staffing_agency: bool = False
    contract: Literal["permanent", "fixed_term", "freelance", "unknown"] = "unknown"
    fit_score: int = Field(ge=0, le=100)
    fit_reasons: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    summary: str = ""


def _messages_for(conn: sqlite3.Connection, job: sqlite3.Row, profile: Profile, cv_text: str) -> list[dict]:
    import yaml

    profile_text = yaml.safe_dump(profile.model_dump(mode="json"), allow_unicode=True, sort_keys=False)
    user = prompts.assess_user_prompt(
        job["title"], job["company"], job["description"] or "", profile_text, cv_text
    )
    return [
        {"role": "system", "content": prompts.ASSESS_SYSTEM},
        {"role": "user", "content": user},
    ]


def _store_assessment(
    conn: sqlite3.Connection,
    model: str,
    job_id: int,
    profile: Profile,
    cv_text: str,
    result: Assessment | None,
    error: str | None,
) -> None:
    phash = profile_hash(profile, cv_text)
    now = utcnow()
    result_json = result.model_dump_json() if result is not None else None
    conn.execute(
        """INSERT INTO assessments (job_id, profile_hash, prompt_version, model, result_json, error, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(job_id, profile_hash, prompt_version) DO UPDATE SET
             model = excluded.model, result_json = excluded.result_json,
             error = excluded.error, created_at = excluded.created_at""",
        (job_id, phash, prompts.ASSESS_PROMPT_VERSION, model, result_json, error, now),
    )
    if result is not None:
        # fill in null salary / remote fields the posting did not provide
        conn.execute(
            """UPDATE jobs SET
                 salary_min = COALESCE(salary_min, ?),
                 salary_max = COALESCE(salary_max, ?),
                 remote = CASE
                   WHEN remote IS NOT NULL THEN remote
                   WHEN ? = 'remote' THEN 1
                   WHEN ? = 'onsite' THEN 0
                   ELSE remote END
               WHERE id = ?""",
            (result.salary_min_eur, result.salary_max_eur, result.remote, result.remote, job_id),
        )


def assess_one(
    conn: sqlite3.Connection, client: LLMClient, job_id: int, profile: Profile, cv_text: str, cfg: AppConfig
) -> bool:
    """Assess a single job, ignoring candidate filters. Returns True on success.

    Only the LLM call is thread-safe; DB reads/writes happen on the caller's
    connection (main thread).
    """
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        return False
    messages = _messages_for(conn, job, profile, cv_text)
    try:
        result = client.chat_json(messages, Assessment)
    except (LLMOutputError, openai.APIError, openai.APIConnectionError) as exc:
        log.warning("assessment failed for job %s: %r", job_id, exc)
        _store_assessment(conn, client.model, job_id, profile, cv_text, None, repr(exc))
        return False
    _store_assessment(conn, client.model, job_id, profile, cv_text, result, None)
    return True


def pending_candidates(
    conn: sqlite3.Connection,
    profile: Profile,
    cv_text: str,
    cfg: AppConfig,
    limit: int | None = None,
) -> list[int]:
    """Ids of unrated candidate jobs, best keyword score first.

    A candidate: active, not hidden, not blocked, long enough description, and
    no successful assessment for the current profile hash / prompt version.
    Every such job is assessed; the BM25 keyword score only orders the batch.
    """
    phash = profile_hash(profile, cv_text)
    sql = """SELECT j.id FROM jobs j
             WHERE j.status = 'active' AND j.hidden = 0 AND j.blocked_reasons = '[]'
               AND length(j.description) >= ?
               AND NOT EXISTS (
                 SELECT 1 FROM assessments a
                 WHERE a.job_id = j.id AND a.profile_hash = ? AND a.prompt_version = ? AND a.error IS NULL)
             ORDER BY j.keyword_score DESC"""
    params: list[object] = [MIN_DESCRIPTION_CHARS, phash, prompts.ASSESS_PROMPT_VERSION]
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return [row["id"] for row in conn.execute(sql, params).fetchall()]


def _build_messages(conn: sqlite3.Connection, job_ids: list[int], profile: Profile, cv_text: str) -> dict[int, list[dict]]:
    """Prompts for the given jobs, built on the caller's thread."""
    messages: dict[int, list[dict]] = {}
    for job_id in job_ids:
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if job is not None:
            messages[job_id] = _messages_for(conn, job, profile, cv_text)
    return messages


def _assess_messages(
    client: LLMClient,
    conn: sqlite3.Connection,
    messages: dict[int, list[dict]],
    profile: Profile,
    cv_text: str,
    cfg: AppConfig,
    on_done: Callable[[int, bool], None] | None = None,
) -> int:
    """Assess every job that has a prompt; returns the number of successes.

    LLM calls run in a worker pool (no DB access inside workers); results are
    written on the caller's thread as they arrive. `on_done(job_id, ok)` is
    invoked after each job's DB write, for progress reporting.
    """
    outcomes: dict[int, Assessment | str] = {}

    def _call(job_id: int) -> None:
        try:
            outcomes[job_id] = client.chat_json(messages[job_id], Assessment)
        except (LLMOutputError, openai.APIError, openai.APIConnectionError) as exc:
            log.warning("assessment failed for job %s: %r", job_id, exc)
            outcomes[job_id] = repr(exc)

    with ThreadPoolExecutor(max_workers=cfg.llm.concurrency) as pool:
        futures = {pool.submit(_call, job_id): job_id for job_id in messages}
        for future in as_completed(futures):
            job_id = futures[future]
            future.result()  # _call swallows its exceptions
            result = outcomes.get(job_id, "missing job")
            if isinstance(result, Assessment):
                _store_assessment(conn, client.model, job_id, profile, cv_text, result, None)
            else:
                _store_assessment(conn, client.model, job_id, profile, cv_text, None, str(result))
            if on_done is not None:
                on_done(job_id, isinstance(result, Assessment))
    return sum(1 for r in outcomes.values() if isinstance(r, Assessment))


def assess_pending(
    conn: sqlite3.Connection, client: LLMClient, profile: Profile, cv_text: str, cfg: AppConfig
) -> int:
    """Assess all unrated candidates (up to llm.max_jobs_per_run); returns the number of successes."""
    candidates = pending_candidates(conn, profile, cv_text, cfg, cfg.llm.max_jobs_per_run)
    if not candidates:
        return 0
    messages = _build_messages(conn, candidates, profile, cv_text)
    ok = _assess_messages(client, conn, messages, profile, cv_text, cfg)
    rescore(conn, profile, cv_text, cfg)
    return ok


def assess_all(
    conn: sqlite3.Connection,
    client: LLMClient,
    profile: Profile,
    cv_text: str,
    cfg: AppConfig,
    limit: int | None = 0,
    on_done: Callable[[int, bool], None] | None = None,
) -> int:
    """Batch-assess every unrated candidate, ignoring llm.max_jobs_per_run.

    `limit` caps the batch size; 0 or None means unlimited (batch_max_jobs
    already resolved by the caller). Returns the number of successful
    assessments. `on_done(job_id, ok)` is invoked after each job is stored, so
    a long batch can report progress.
    """
    candidates = pending_candidates(conn, profile, cv_text, cfg, limit)
    if not candidates:
        return 0
    messages = _build_messages(conn, candidates, profile, cv_text)
    ok = _assess_messages(client, conn, messages, profile, cv_text, cfg, on_done)
    rescore(conn, profile, cv_text, cfg)
    return ok