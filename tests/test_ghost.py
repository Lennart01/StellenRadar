from datetime import UTC, datetime, timedelta

from stellenradar.ghost import ghost_eval, update_ghosts


def _job_row(**overrides):
    row = {
        "first_seen_at": (datetime.now(UTC) - timedelta(days=10)).isoformat(timespec="seconds"),
        "first_posted_at": None,
        "last_seen_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "repost_count": 0,
        "title": "Python Entwickler",
    }
    row.update(overrides)
    return row


def test_ghost_130_days_two_reposts():
    job = _job_row(
        first_seen_at=(datetime.now(UTC) - timedelta(days=130)).isoformat(timespec="seconds"),
        repost_count=2,
    )
    score, reasons = ghost_eval(job)
    assert score == 90
    assert reasons == ["open_120d", "reposted_2x"]


def test_ghost_open_60d():
    job = _job_row(
        first_seen_at=(datetime.now(UTC) - timedelta(days=70)).isoformat(timespec="seconds"),
    )
    score, reasons = ghost_eval(job)
    assert score == 40
    assert reasons == ["open_60d"]


def test_ghost_reposted_4x():
    job = _job_row(repost_count=4)
    score, reasons = ghost_eval(job)
    assert score == 50
    assert reasons == ["reposted_4x"]


def test_ghost_talent_pool():
    job = _job_row(title="TalentePool Initiativbewerbung")
    score, reasons = ghost_eval(job)
    assert "talent_pool" in reasons
    assert score == 30


def test_ghost_clamped_and_zero():
    job = _job_row(first_seen_at=(datetime.now(UTC) - timedelta(days=200)).isoformat(timespec="seconds"), repost_count=9)
    score, _ = ghost_eval(job)
    assert score == 100
    assert ghost_eval(_job_row())[0] == 0


def test_update_ghosts_writes_db(conn, now):
    conn.execute(
        """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm, first_seen_at, last_seen_at, repost_count)
           VALUES ('x','Python Entwickler','Acme','python entwickler','acme', ?, ?, 2)""",
        (
            (datetime.now(UTC) - timedelta(days=130)).isoformat(timespec="seconds"),
            now,
        ),
    )
    update_ghosts(conn)
    row = conn.execute("SELECT ghost_score, ghost_reasons FROM jobs").fetchone()
    assert row["ghost_score"] == 90
    assert "open_120d" in row["ghost_reasons"]


def test_mark_gone_keeps_recent_scraper_posting(conn, now):
    from stellenradar.dedup import upsert_posting
    from stellenradar.ghost import mark_gone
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
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat(timespec="seconds")
    conn.execute("UPDATE postings SET last_seen_at = ?", (old,))
    conn.execute("UPDATE jobs SET last_seen_at = ?", (old,))
    mark_gone(conn, now, gone_after_days=7, scraper_gone_after_days=45)
    statuses = dict(
        conn.execute("SELECT source_id, status FROM postings").fetchall()
    )
    assert statuses["API1"] == "gone"  # api window (7d) expired
    assert statuses["SCR1"] == "active"  # scraper window (45d) not expired