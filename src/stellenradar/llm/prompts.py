"""System prompts and truncation for LLM calls."""

from __future__ import annotations

ASSESS_PROMPT_VERSION = 1

JOB_DESC_MAX = 12_000
CV_MAX = 8_000

ASSESS_SYSTEM = """\
You assess job postings for a candidate. Base every judgement on evidence in the posting and the CV; \
never invent facts.

Rubric for fit_score (0-100):
- 90+: nearly all requirements met at the right level.
- 70-89: strong match with minor gaps.
- 40-69: partial match.
- <40: poor match.

Extract the structured fields faithfully from the posting. Use "unknown" when the posting does not say.
Salary fields are yearly gross EUR: multiply monthly amounts by 12; use null for hourly rates or when no salary is stated.
"""

COVER_LETTER_SYSTEM = """\
You write a job application cover letter (Anschreiben).

Rules:
- Write in the language of the job posting (German postings get a German letter).
- No address block, no contact details block, no date line.
- At most 350 words.
- Connect concrete experience from the CV to the posting's requirements; quote specifics.
- Never invent facts that are not in the CV.
- Plain text, professional tone.
"""


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[... truncated ...]"


def assess_user_prompt(job_title: str, job_company: str, job_description: str, profile_text: str, cv_text: str) -> str:
    return f"""## Candidate profile (YAML)
{truncate(profile_text, 2000)}

## CV
{truncate(cv_text, CV_MAX)}

## Job posting
Title: {job_title}
Company: {job_company}

Description:
{truncate(job_description, JOB_DESC_MAX)}

Assess this posting for the candidate. Return JSON matching the schema."""


def cover_letter_user_prompt(
    job_title: str, job_company: str, job_description: str, profile_text: str, cv_text: str, assessment_summary: str
) -> str:
    return f"""## Candidate profile (YAML)
{truncate(profile_text, 2000)}

## CV
{truncate(cv_text, CV_MAX)}

## Job posting
Title: {job_title}
Company: {job_company}
Assessment summary: {assessment_summary}

Description:
{truncate(job_description, JOB_DESC_MAX)}

Write the Anschreiben now."""


def profile_draft_user_prompt(cv_text: str) -> str:
    return f"""## CV
{truncate(cv_text, CV_MAX)}

Draft a StellenRadar profile from this CV. Infer target_titles from the person's recent roles, \
must_have from the technologies they actually use, seniority from their career stage, and \
languages from the CV language evidence. German job market conventions apply. \
Return JSON matching the schema."""