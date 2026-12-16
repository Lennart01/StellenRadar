"""System prompts and truncation for LLM calls."""

from __future__ import annotations

ASSESS_PROMPT_VERSION = 3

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

Location counts: compare the job location and remote policy with the profile's locations \
(umkreis_km is the acceptable radius) and its remote setting. A job the candidate cannot \
reach and cannot do remotely is a poor match whatever the skills.

Extract the structured fields faithfully from the posting. Use "unknown" when the posting does not say.
key_requirements lists the main skills, qualifications, certificates or tools the posting requires.
Salary fields are yearly gross EUR: multiply monthly amounts by 12; use null for hourly rates or when no salary is stated.
Today's date is given in the user message; use it to judge posting recency and any relative time reference.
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


def assess_user_prompt(
    job_title: str,
    job_company: str,
    job_description: str,
    profile_text: str,
    cv_text: str,
    job_location: str = "",
    job_remote: str = "unknown",
    today: str = "",
) -> str:
    return f"""## Candidate profile (YAML)
{truncate(profile_text, 2000)}

## CV
{truncate(cv_text, CV_MAX)}

## Job posting
Title: {job_title}
Company: {job_company}
Location: {job_location or "unknown"}
Remote: {job_remote}
Today's date: {today}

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


SALARY_PROMPT_VERSION = 1

SALARY_SYSTEM = """\
You estimate the yearly gross salary in EUR for one job posting in Germany.
Use, in this order of weight: a salary stated in the posting; the employer's kununu salary
ranges for the role closest to the posting (match by role, not by exact title); the role,
seniority, location and employer rating. If no kununu role fits, set kununu_role to null and
estimate from the posting and German market rates for the role and region.
low_eur <= estimate_eur <= high_eur. rationale: at most 3 sentences naming the evidence used.
"""


def salary_user_prompt(
    job_title: str,
    job_company: str,
    job_location: str,
    job_remote: str,
    posted_salary: str,
    seniority: str,
    contract: str,
    job_description: str,
    kununu_block: str,
) -> str:
    return f"""## Job posting
Title: {job_title}
Company: {job_company}
Location: {job_location or "unknown"}
Remote: {job_remote}
Seniority: {seniority}
Contract: {contract}
Salary stated in the posting: {posted_salary}

## Posting description
{truncate(job_description, 4000)}

## kununu
{kununu_block}

Return JSON matching the schema."""


def profile_draft_user_prompt(cv_text: str) -> str:
    return f"""## CV
{truncate(cv_text, CV_MAX)}

Draft a StellenRadar profile from this CV. Infer target_titles from the person's recent roles, \
written the way German job ads in their field name them; must_have from the core skills, \
qualifications or tools the CV shows; seniority from their career stage; and languages from \
the CV language evidence. German job market conventions apply. \
Return JSON matching the schema."""