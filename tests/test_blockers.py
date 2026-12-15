import sqlite3

from stellenradar.matching.blockers import pre_blockers
from stellenradar.profile import Profile


def _job(**overrides) -> sqlite3.Row:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE jobs (title_norm TEXT, company TEXT, company_norm TEXT, description TEXT, salary_max INTEGER)"""
    )
    row = {
        "title_norm": "python entwickler",
        "company": "Acme",
        "company_norm": "acme",
        "description": "",
        "salary_max": None,
    }
    row.update(overrides)
    conn.execute(
        "INSERT INTO jobs (title_norm, company, company_norm, description, salary_max) VALUES (?, ?, ?, ?, ?)",
        (row["title_norm"], row["company"], row["company_norm"], row["description"], row["salary_max"]),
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
    reasons = pre_blockers(_job(company="Randstad Deutschland GmbH", company_norm="randstad deutschland"), profile)
    assert "zeitarbeit" in reasons


def test_randstad_allowed_when_not_blocking():
    profile = Profile(block_zeitarbeit=False)
    reasons = pre_blockers(_job(company="Randstad Deutschland GmbH", company_norm="randstad deutschland"), profile)
    assert "zeitarbeit" not in reasons


def test_zeitarbeit_description():
    profile = Profile(block_zeitarbeit=True)
    desc = "Wir überlassen Arbeitnehmerüberlassung an unsere Partner."
    reasons = pre_blockers(_job(description=desc), profile)
    assert "zeitarbeit" in reasons


def test_personaldienstleister_provider_form_blocks():
    # the provider stem (Personaldienstleister) is the term staffing ads use for
    # themselves; blocking only the service stem (…leistung/en) let them through
    profile = Profile(block_zeitarbeit=True)
    desc = "Unser Auftraggeber ist ein bekannter Personaldienstleister in der Region."
    reasons = pre_blockers(_job(description=desc), profile)
    assert "zeitarbeit" in reasons


def test_personaldienstleister_genitive_and_compound_block():
    profile = Profile(block_zeitarbeit=True)
    for desc in (
        "Tätigkeit für einen Personaldienstleisters",
        "Partner eines Personaldienstleistungsunternehmens",
    ):
        assert "zeitarbeit" in pre_blockers(_job(description=desc), profile), desc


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


def test_seniority_no_false_positives():
    profile = Profile(seniority=["mid", "senior"])
    # "unerfahren" contains "erfahren" but must not classify as senior
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="unerfahrene entwickler"), profile))
    # "einleitung"/"ableitung" contain "leitung" but are not "lead"
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="einleitung in prozesse"), profile))
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="ableitung von kosten"), profile))
    # "Sr." is a Spanish honorific, not "senior"
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="sr. python entwickler"), profile))


def test_seniority_still_matches_real_signals():
    # a class outside the profile's seniority is blocked with its reason
    profile = Profile(seniority=["mid", "senior"])
    assert "seniority:lead" in pre_blockers(_job(title_norm="leitung fachbereich"), profile)
    assert "seniority:student" in pre_blockers(_job(title_norm="werkstudent python"), profile)
    # matching classes are not blocked
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="senior python entwickler"), profile))
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="erfahrener entwickler"), profile))


def test_compound_leitung_is_lead_but_einleitung_is_not():
    profile = Profile(seniority=["mid"])
    assert "seniority:lead" in pre_blockers(_job(title_norm="teamleitung softwareentwicklung"), profile)
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="einleitung"), profile))
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="weiterleitung von mails"), profile))


def test_compound_leiter_titles_are_lead():
    # word-bounded \bleiter\b missed the common compounds; they must classify as lead
    profile = Profile(seniority=["mid", "senior"])
    for title in ("teamleiter", "projektleiter", "abteilungsleiter", "referatsleiter", "teamleiterin"):
        assert "seniority:lead" in pre_blockers(_job(title_norm=title), profile), title


def test_tourleiter_stays_out_of_the_lead_block():
    # the reason \bleiter\b was bounded: "tourleiter" must not classify as lead
    profile = Profile(seniority=["mid", "senior"])
    assert not any(r.startswith("seniority:") for r in pre_blockers(_job(title_norm="tourleiter"), profile))


def test_agency_match_is_whole_word_on_company():
    profile = Profile(block_zeitarbeit=True)
    for company in ("Haystack Analytics", "Carwash GmbH"):
        assert "zeitarbeit" not in pre_blockers(_job(company=company, company_norm=company.lower()), profile)
    for company in ("Hays AG", "DIS AG"):
        assert "zeitarbeit" in pre_blockers(_job(company=company, company_norm=company.lower()), profile)


def test_must_have_with_sharp_s_matches():
    desc = "Wir sitzen an der Straße 1 und suchen Verstärkung. " * 8
    profile = Profile(must_have=["Straße"])
    assert not any(r.startswith("missing:") for r in pre_blockers(_job(description=desc), profile))


def test_seniority_paren_applies_to_the_enclosing_pair_only():
    profile = Profile(seniority=["mid"])
    reasons = pre_blockers(_job(title_norm="(m/w/d) senior entwickler (remote)"), profile)
    assert "seniority:senior" in reasons
