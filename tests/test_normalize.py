from datetime import date

from stellenradar.normalize import fingerprint, html_to_md, norm_city, norm_company, norm_title, parse_date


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


def test_norm_city_region_parenthetical_after_transliteration():
    assert norm_city("Munich (Oberbayern)") == "muenchen"
    assert norm_city("Cologne (North rhine-westphalia)") == "koeln"
    assert norm_city("Erfurt (Thüringen)") == "erfurt"


def test_norm_city_keeps_frankfurt_oder_distinct():
    assert norm_city("Frankfurt an der Oder") == "frankfurt (oder)"
    assert norm_city("Frankfurt an der Oder") == norm_city("Frankfurt (Oder)")
    assert norm_city("Ebersbach an der Fils") == "ebersbach"


def test_fingerprint_stable():
    a = fingerprint("acme", "python entwickler", "berlin")
    b = fingerprint("acme", "python entwickler", "berlin")
    c = fingerprint("acme", "python entwickler", "munich")
    assert a == b
    assert a != c
    assert len(a) == 16


def test_parse_date():
    assert parse_date("2026-01-15") == date(2026, 1, 15)
    assert parse_date("2026-01-15T10:30:00Z") == date(2026, 1, 15)
    assert parse_date("20260115") == date(2026, 1, 15)
    assert parse_date("") is None
    assert parse_date(None) is None
    assert parse_date("not-a-date") is None
    assert parse_date("2026-13-45") is None


def test_html_to_md_does_not_double_unescape():
    # markdownify unescapes entities itself; "&amp;lt;" must become "&lt;",
    # not "<".
    assert "<" not in html_to_md("<p>&amp;lt;</p>")


def test_norm_company_strips_trailing_punctuation():
    # trailing dots blocked the legal-form suffix match before the fix
    assert norm_company("Acme GmbH.") == "acme"
    assert norm_company("Acme GmbH & Co. KG.") == "acme"
    assert norm_company("Foo Ltd.") == "foo"
    assert norm_company("Banco S.A.") == "banco"
    assert norm_company("Acme B.V.") == "acme"
    assert norm_company("Baz e.V.") == "baz"


def test_norm_city_strips_region_parentheticals_but_keeps_city_qualifiers():
    assert norm_city("Karlsruhe (Baden)") == "karlsruhe"
    assert norm_city("München (Oberbayern)") == "muenchen"
    # "Frankfurt (Oder)" is a different city than Frankfurt am Main
    assert norm_city("Frankfurt (Oder)") == "frankfurt (oder)"