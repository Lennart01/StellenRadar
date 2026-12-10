"""Anschreiben generation."""

from __future__ import annotations

import sqlite3

import yaml

from ..profile import Profile
from ..util import utcnow
from . import prompts
from .assess import Assessment
from .client import LLMClient


def generate(job: sqlite3.Row, assessment: Assessment | None, profile: Profile, cv_text: str, client: LLMClient) -> str:
    """Generate a cover letter for one job. Does not persist."""
    profile_text = yaml.safe_dump(profile.model_dump(mode="json"), allow_unicode=True, sort_keys=False)
    summary = assessment.summary if assessment else ""
    user = prompts.cover_letter_user_prompt(
        job["title"], job["company"], job["description"] or "", profile_text, cv_text, summary
    )
    return client.chat_text(
        [
            {"role": "system", "content": prompts.COVER_LETTER_SYSTEM},
            {"role": "user", "content": user},
        ]
    )


def persist_cover_letter(conn: sqlite3.Connection, job_id: int, text: str) -> None:
    """Store the letter on the application, creating a stage='interested' entry if needed."""
    now = utcnow()
    existing = conn.execute("SELECT stage FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO applications (job_id, stage, cover_letter, updated_at) VALUES (?, 'interested', ?, ?)",
            (job_id, text, now),
        )
        conn.execute(
            "INSERT INTO application_events (job_id, from_stage, to_stage, at) VALUES (?, NULL, 'interested', ?)",
            (job_id, now),
        )
    else:
        conn.execute(
            "UPDATE applications SET cover_letter = ?, updated_at = ? WHERE job_id = ?",
            (text, now, job_id),
        )