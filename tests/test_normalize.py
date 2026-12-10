from stellenradar.normalize import fingerprint, norm_city, norm_company, norm_title


def test_norm_title_strips_gender_and_casefolds():
    assert norm_title("(Senior) Python Entwickler (m/w/d)") == "(senior) python entwickler"


def test_norm_title_various_gender_tags():
    assert norm_title("Entwickler m/w/d") == "entwickler"
    assert norm_title("Entwicklerin (all genders)") == "entwicklerin"
    assert norm_title("Data Engineer w/m/d in Berlin") == "data engineer in berlin"


def test_norm_company_strips_legal_forms_and_whitespace():
    assert norm_company("BearingPoint  GmbH") == "bearingpoint"
    assert norm_company("Randstad Deutschland GmbH & Co. KG") == "randstad deutschland"
    assert norm_company("Acme, Inc.") == "acme"


def test_norm_city():
    assert norm_city("Frankfurt am Main") == "frankfurt"
    assert norm_city("Frankfurt, Hessen") == "frankfurt"
    assert norm_city("Munich") == "muenchen"
    assert norm_city("München") == "muenchen"
    assert norm_city("Köln") == "koeln"
    assert norm_city("Halle (Saale)") == "halle"


def test_fingerprint_stable():
    a = fingerprint("acme", "python entwickler", "berlin")
    b = fingerprint("acme", "python entwickler", "berlin")
    c = fingerprint("acme", "python entwickler", "munich")
    assert a == b
    assert a != c
    assert len(a) == 16