"""LLM salary estimate from the posting plus the employer's kununu data."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..config import AppConfig
from ..kununu import QUALIFYING_JOBS_SQL
from ..util import utcnow
from . import prompts
from .assess import Assessment, _job_row
from .client import LLMClient

log = logging.getLogger(__name__)


class SalaryEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kununu_role: str | None = Field(
        default=None, description="kununu role the estimate is based on; null if no kununu role fits"
    )
    estimate_eur: int = Field(ge=0, description="Yearly gross salary in EUR")
    low_eur: int = Field(ge=0)
    high_eur: int = Field(ge=0)
    rationale: str = ""

    @model_validator(mode="after")
    def _ordered(self) -> SalaryEstimate:
        if not self.low_eur <= self.estimate_eur <= self.high_eur:
            raise ValueError("need low_eur <= estimate_eur <= high_eur")
        return self


def pending_estimates(conn: sqlite3.Connection, cfg: AppConfig) -> list[int]:
    """Qualifying jobs whose employer was looked up and whose estimate is missing, failed or stale."""
    if cfg.kununu.max_estimates_per_run == 0:
        return []
    rows = conn.execute(
        f"""SELECT j.id FROM jobs j
            JOIN kununu_companies k ON k.company_norm = j.company_norm
            LEFT JOIN salary_estimates s ON s.job_id = j.id
            WHERE {QUALIFYING_JOBS_SQL}
              AND (s.job_id IS NULL OR s.error IS NOT NULL
                   OR s.kununu_fetched_at != k.fetched_at OR s.prompt_version != :version)
            ORDER BY j.final_score DESC, j.id
            LIMIT :limit""",
        {
            "score_above": cfg.kununu.score_above,
            "version": prompts.SALARY_PROMPT_VERSION,
            "limit": cfg.kununu.max_estimates_per_run,
        },
    ).fetchall()
    return [r["id"] for r in rows]


def _kununu_block(company: sqlite3.Row) -> str:
    if not company["slug"]:
        return "No kununu profile found for this employer."
    score = f"{company['score']:.1f}" if company["score"] is not None else "n/a"
    reviews = company["reviews"] if company["reviews"] is not None else "?"
    lines = [f"Employer: {company['name']} · kununu score {score}/5 ({reviews} reviews)"]
    try:
        ranges = json.loads(company["salary_ranges_json"])
    except ValueError:
        ranges = []
    if not ranges:
        lines.append("No salary data on kununu.")
    for r in ranges:
        lines.append(
            f"- {r['role']}: min {r['min']} · median {r['median']} · avg {r['average']} · max {r['max']} EUR"
            f" ({r['entries']} entries)"
        )
    return "\n".join(lines)


def _posted_salary(job: sqlite3.Row) -> str:
    lo, hi = job["salary_min"], job["salary_max"]
    if lo is None and hi is None:
        return "not stated"
    return f"{lo if lo is not None else '?'}–{hi if hi is not None else '?'} EUR/year"


def _build_messages(conn: sqlite3.Connection, job_ids: list[int]) -> dict[int, tuple[list[dict], str]]:
    """(prompt, kununu_companies.fetched_at) per job, built on the caller's thread."""
    out: dict[int, tuple[list[dict], str]] = {}
    for job_id in job_ids:
        try:
            job = _job_row(conn, job_id)
            if job is None:
                continue
            company = conn.execute(
                "SELECT * FROM kununu_companies WHERE company_norm = ?", (job["company_norm"],)
            ).fetchone()
            if company is None:
                continue
            seniority = contract = "unknown"
            row = conn.execute(
                "SELECT result_json FROM assessments WHERE job_id = ? AND error IS NULL "
                "ORDER BY created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
            if row is not None and row["result_json"]:
                try:
                    assessment = Assessment.model_validate_json(row["result_json"])
                    seniority, contract = assessment.seniority, assessment.contract
                except ValueError:
                    pass
            user = prompts.salary_user_prompt(
                job["title"],
                job["company"],
                job["locations_raw"] or job["city"] or "",
                {1: "yes", 0: "no"}.get(job["remote"], "unknown"),
                _posted_salary(job),
                seniority,
                contract,
                job["description"] or "",
                _kununu_block(company),
            )
            out[job_id] = (
                [{"role": "system", "content": prompts.SALARY_SYSTEM}, {"role": "user", "content": user}],
                company["fetched_at"],
            )
        except Exception:
            log.exception("could not build the salary prompt for job %s", job_id)
    return out


_STORE_OK = """
INSERT INTO salary_estimates (job_id, estimate_eur, low_eur, high_eur, kununu_role, rationale,
                              model, prompt_version, kununu_fetched_at, error, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
ON CONFLICT(job_id) DO UPDATE SET
  estimate_eur = excluded.estimate_eur, low_eur = excluded.low_eur, high_eur = excluded.high_eur,
  kununu_role = excluded.kununu_role, rationale = excluded.rationale, model = excluded.model,
  prompt_version = excluded.prompt_version, kununu_fetched_at = excluded.kununu_fetched_at,
  error = NULL, created_at = excluded.created_at
"""

# a failure keeps the previous estimate's values
_STORE_ERROR = """
INSERT INTO salary_estimates (job_id, model, prompt_version, kununu_fetched_at, error, created_at)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(job_id) DO UPDATE SET error = excluded.error, created_at = excluded.created_at
"""


def estimate_pending(
    conn: sqlite3.Connection,
    client: LLMClient,
    cfg: AppConfig,
    on_done: Callable[[int, bool], None] | None = None,
) -> int:
    """Estimate every pending job (up to kununu.max_estimates_per_run); returns the number of successes.

    `on_done(job_id, ok)` is invoked after each job is stored, so a long batch
    can report progress.
    """
    job_ids = pending_estimates(conn, cfg)
    if not job_ids:
        return 0
    messages = _build_messages(conn, job_ids)
    outcomes: dict[int, SalaryEstimate | str] = {}

    def _call(job_id: int) -> None:
        try:
            outcomes[job_id] = client.chat_json(messages[job_id][0], SalaryEstimate)
        except Exception as exc:  # noqa: BLE001 - a worker exception must not abort the batch
            log.warning("salary estimate failed for job %s: %r", job_id, exc)
            outcomes[job_id] = repr(exc)

    ok = 0
    with ThreadPoolExecutor(max_workers=cfg.llm.concurrency) as pool:
        futures = {pool.submit(_call, job_id): job_id for job_id in messages}
        for future in as_completed(futures):
            job_id = futures[future]
            future.result()
            result = outcomes.get(job_id, "missing job")
            fetched_at = messages[job_id][1]
            now = utcnow()
            if isinstance(result, SalaryEstimate):
                conn.execute(
                    _STORE_OK,
                    (
                        job_id,
                        result.estimate_eur,
                        result.low_eur,
                        result.high_eur,
                        result.kununu_role,
                        result.rationale,
                        client.model,
                        prompts.SALARY_PROMPT_VERSION,
                        fetched_at,
                        now,
                    ),
                )
                ok += 1
            else:
                conn.execute(
                    _STORE_ERROR,
                    (job_id, client.model, prompts.SALARY_PROMPT_VERSION, fetched_at, str(result), now),
                )
            if on_done is not None:
                on_done(job_id, isinstance(result, SalaryEstimate))
    conn.commit()
    return ok
