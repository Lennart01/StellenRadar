import json
from datetime import UTC, datetime, timedelta

from stellenradar.ghost import ghost_eval, mark_gone, update_ghosts


def _iso(days: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


def _date(days: int = 0) -> str:
    """Date string `days` in the past (negative: in the future)."""
    return (datetime.now(UTC) - timedelta(days=days)).date().isoformat()


def _job_row(**overrides):
    row = {
        "first_seen_at": _iso(10),
        "first_posted_at": None,
        "last_seen_at": _iso(),
        "repost_count": 0,
        "title": "Python Entwickler",
    }
    row.update(overrides)
    return row


def test_ghost_130_days_two_reposts():
    job = _job_row(first_seen_at=_iso(130), repost_count=2)
    score, reasons = ghost_eval(job)
    assert score == 70
    assert reasons == ["open_120d", "reposted_2x"]


def test_ghost_open_60d():
    job = _job_row(first_seen_at=_iso(70))
    score, reasons = ghost_eval(job)
    assert score == 25
    assert reasons == ["open_60d"]


def test_ghost_age_alone_is_not_a_ghost():
    score, reasons = ghost_eval(_job_row(first_seen_at=_iso(130)))
    assert score == 40
    assert reasons == ["open_120d"]


def test_ghost_reposted_4x():
    job = _job_row(repost_count=4)
    score, reasons = ghost_eval(job)
    assert score == 50
    assert reasons == ["reposted_4x"]


def test_ghost_talent_pool():
    job = _job_row(title="TalentePool Initiativbewerbung")
    score, reasons = ghost_eval(job)
    assert "talent_pool" in reasons
    assert score == 50


def test_ghost_clamped_and_zero():
    job = _job_row(first_seen_at=_iso(200), repost_count=9, title="Talentpool Python")
    score, _ = ghost_eval(job)
    assert score == 100  # 40 + 50 + 50 clamps
    assert ghost_eval(_job_row())[0] == 0


def test_ghost_ba_republish_and_passed_start_add_up():
    ba_raw = {
        "datumErsteVeroeffentlichung": _date(130),
        "veroeffentlichungszeitraum": {"von": _date(5)},
        "eintrittszeitraum": {"von": _date(100)},
    }
    score, reasons = ghost_eval(_job_row(first_seen_at=_iso(130)), ba_raw)
    assert score == 85
    assert reasons == ["open_120d", "republished", "start_passed"]


def test_ghost_future_start_date_suppresses_age():
    # Volontariat/Ausbildung ads run early on purpose
    ba_raw = {"eintrittszeitraum": {"von": _date(-60)}}
    score, reasons = ghost_eval(_job_row(first_seen_at=_iso(130)), ba_raw)
    assert score == 0
    assert reasons == []


def test_ghost_ba_dates_unparseable_are_skipped():
    ba_raw = {"eintrittszeitraum": {"von": "bald"}, "veroeffentlichungszeitraum": "x"}
    score, reasons = ghost_eval(_job_row(first_seen_at=_iso(70)), ba_raw)
    assert (score, reasons) == (25, ["open_60d"])


def test_update_ghosts_writes_db(conn, now):
    conn.execute(
        """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm, first_seen_at, last_seen_at, repost_count)
           VALUES ('x','Python Entwickler','Acme','python entwickler','acme', ?, ?, 2)""",
        (_iso(130), now),
    )
    update_ghosts(conn)
    row = conn.execute("SELECT ghost_score, ghost_reasons FROM jobs").fetchone()
    assert row["ghost_score"] == 70
    assert "open_120d" in row["ghost_reasons"]


def test_update_ghosts_uses_latest_ba_raw(conn, now):
    conn.execute(
        """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm, first_seen_at, last_seen_at)
           VALUES ('x','Python Entwickler','Acme','python entwickler','acme', ?, ?)""",
        (_iso(130), now),
    )
    ba_raw = {"eintrittszeitraum": {"von": _date(100)}}
    conn.execute(
        """INSERT INTO postings (job_id, source, source_kind, source_id, url, title, company, first_seen_at,
                                 last_seen_at, raw_json)
           VALUES (1, 'arbeitsagentur', 'api', 'BA1', 'https://example.com', 'x', 'Acme', ?, ?, ?)""",
        (_iso(130), now, json.dumps(ba_raw)),
    )
    update_ghosts(conn)
    row = conn.execute("SELECT ghost_score, ghost_reasons FROM jobs").fetchone()
    assert row["ghost_score"] == 65
    assert json.loads(row["ghost_reasons"]) == ["open_120d", "start_passed"]


def _seed_old_postings(conn, now):
    from stellenradar.dedup import upsert_posting
    from stellenradar.models import Posting, SourceKind

    def p(source_id: str, kind: SourceKind) -> Posting:
        return Posting(
            source="indeed" if kind == SourceKind.scraper else "arbeitsagentur",
            source_kind=kind,
            source_id=source_id,
            url=f"https://example.com/{source_id}",
            title="Python Entwickler",
            company="Acme",
            city="Berlin",
        )

    upsert_posting(conn, p("API1", SourceKind.api), now)
    upsert_posting(conn, p("SCR1", SourceKind.scraper), now)
    old = _iso(30)
    conn.execute("UPDATE postings SET last_seen_at = ?", (old,))
    conn.execute("UPDATE jobs SET last_seen_at = ?", (old,))


def test_mark_gone_keeps_recent_scraper_posting(conn, now):
    _seed_old_postings(conn, now)
    mark_gone(
        conn, now, gone_after_days=7, scraper_gone_after_days=45, healthy_sources={"arbeitsagentur", "indeed"}
    )
    statuses = dict(conn.execute("SELECT source_id, status FROM postings").fetchall())
    assert statuses["API1"] == "gone"  # api window (7d) expired
    assert statuses["SCR1"] == "active"  # scraper window (45d) not expired


def test_mark_gone_skips_unhealthy_sources(conn, now):
    _seed_old_postings(conn, now)
    mark_gone(conn, now, gone_after_days=7, scraper_gone_after_days=45, healthy_sources=set())
    statuses = dict(conn.execute("SELECT source_id, status FROM postings").fetchall())
    assert statuses["API1"] == "active"  # crawl failed: absence proves nothing
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "active"


def test_ghost_negative_open_days_scores_zero():
    # last_seen before first_seen (bad/clock-skewed timestamps) must not
    # produce a negative age or a ghost score
    job = _job_row(first_seen_at=_iso(10), last_seen_at=_iso(30), repost_count=4)
    score, reasons = ghost_eval(job)
    assert score == 0
    assert reasons == []
