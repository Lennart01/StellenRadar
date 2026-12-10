import sqlite3

from stellenradar.matching.blockers import pre_blockers
from stellenradar.profile import Profile


def _job(**overrides) -> sqlite3.Row:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE jobs (title_norm TEXT, company_norm TEXT, description TEXT, salary_max INTEGER)"""
    )
    row = {
        "title_norm": "python entwickler",
        "company_norm": "acme",
        "description": "",
        "salary_max": None,
    }
    row.update(overrides)
    conn.execute(
        "INSERT INTO jobs (title_norm, company_norm, description, salary_max) VALUES (?, ?, ?, ?)",
        (row["title_norm"], row["company_norm"], row["description"], row["salary_max"]),
    )
    return conn.execute("SELECT * FROM jobs").fetchone()


def test_werkstudent_blocked_for_mid_senior():
    profile = Profile(seniority=["mid", "senior"])
    reasons = pre_blockers(_job(title_norm="werkstudent python entwickler"), profile)
    assert "seniority:student" in reasons


def test_senior_in_parens_not_blocked_for_mid():
    profile = Profile(seniority=["mid"])
    reasons = pre_blockers(_job(title_norm="(senior) backend engineer"), profile)
    assert not any(r.startswith("seniority:") for r in reasons)


def test_missing_must_have_alternatives():
    desc = "Wir suchen-experten. " + ("Azure Cloud Erfahrung von Vorteil. " * 12)
    assert len(desc) >= 300
    profile = Profile(must_have=[["aws", "gcp"]])
    reasons = pre_blockers(_job(description=desc), profile)
    assert "missing:aws|gcp" in reasons


def test_missing_satisfied_by_any_alternative():
    desc = "Aws Kenntnisse zwingend erforderlich. " + ("Wir bieten Entwicklung. " * 12)
    profile = Profile(must_have=[["aws", "gcp"]])
    reasons = pre_blockers(_job(description=desc), profile)
    assert not any(r.startswith("missing:") for r in reasons)


def test_cpp_match():
    desc = "Kenntnisse in C++ sind erforderlich. " + ("Wir entwickeln Software. " * 12)
    profile = Profile(must_have=["c++"])
    reasons = pre_blockers(_job(description=desc), profile)
    assert not reasons


def test_randstad_blocked():
    profile = Profile(block_zeitarbeit=True)
    reasons = pre_blockers(_job(company_norm="randstad deutschland"), profile)
    assert "zeitarbeit" in reasons


def test_randstad_allowed_when_not_blocking():
    profile = Profile(block_zeitarbeit=False)
    reasons = pre_blockers(_job(company_norm="randstad deutschland"), profile)
    assert "zeitarbeit" not in reasons


def test_zeitarbeit_description():
    profile = Profile(block_zeitarbeit=True)
    desc = "Wir überlassen Arbeitnehmerüberlassung an unsere Partner."
    reasons = pre_blockers(_job(description=desc), profile)
    assert "zeitarbeit" in reasons


def test_excluded_title():
    profile = Profile(exclude_title_keywords=["werkstudent"])
    reasons = pre_blockers(_job(title_norm="werkstudent python"), profile)
    assert "excluded_title:werkstudent" in reasons


def test_excluded_company():
    profile = Profile(exclude_companies=["Acme GmbH"])
    reasons = pre_blockers(_job(company_norm="acme"), profile)
    assert "excluded_company" in reasons


def test_salary_below_min():
    profile = Profile(min_salary_eur=60000)
    reasons = pre_blockers(_job(salary_max=50000), profile)
    assert "salary_below_min" in reasons
    # unknown salary never blocks
    assert "salary_below_min" not in pre_blockers(_job(salary_max=None), profile)


def test_must_have_skipped_without_description():
    profile = Profile(must_have=["kubernetes"])
    reasons = pre_blockers(_job(description=""), profile)
    assert not any(r.startswith("missing:") for r in reasons)