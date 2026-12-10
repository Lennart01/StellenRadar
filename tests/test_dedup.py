from datetime import UTC, datetime, timedelta

from stellenradar.dedup import apply_description, upsert_posting
from stellenradar.ghost import mark_gone, recount_reposts
from stellenradar.models import Posting, SourceKind


def _iso(days: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


def posting(source="arbeitsagentur", source_id="X1", **kw) -> Posting:
    defaults = {
        "source": source,
        "source_kind": SourceKind.api if source == "arbeitsagentur" else SourceKind.scraper,
        "source_id": source_id,
        "url": f"https://example.com/{source_id}",
        "title": "Python Entwickler (m/w/d)",
        "company": "Acme GmbH",
        "city": "Berlin",
        "description": "",
    }
    defaults.update(kw)
    return Posting(**defaults)


def test_same_posting_twice(conn, now):
    p = posting()
    assert upsert_posting(conn, p, now) == "new"
    assert upsert_posting(conn, p, now) == "seen"
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == 1


def test_cross_source_same_job_attaches_without_repost(conn, now):
    assert upsert_posting(conn, posting("arbeitsagentur", "BA1"), now) == "new"
    result = upsert_posting(conn, posting("indeed", "IN1"), now)
    assert result == "attached"
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["repost_count"] == 0
    assert conn.execute("SELECT COUNT(*) FROM postings").fetchone()[0] == 2


def test_same_source_new_id_after_gone_is_repost(conn, now):
    # second posting of the same job from the same source, first one gone:
    # the upsert reactivates a gone job only via _find_job_match, but here the
    # job is still active, so this is an attach; the repost is counted by
    # recount_reposts because the first posting stopped being seen.
    assert upsert_posting(conn, posting("indeed", "IN1"), now) == "new"
    conn.execute("UPDATE postings SET last_seen_at = ? WHERE source_id = 'IN1'", (_iso(days=1),))
    result = upsert_posting(conn, posting("indeed", "IN2"), now)
    assert result == "attached"
    recount_reposts(conn)
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["repost_count"] == 1

def test_gone_then_new_posting_is_repost(conn, now):
    assert upsert_posting(conn, posting(), now) == "new"
    # mark_gone marks postings gone before jobs; a reactivated job is a repost
    conn.execute("UPDATE postings SET status = 'gone', last_seen_at = ?", (_iso(days=1),))
    conn.execute("UPDATE jobs SET status = 'gone'")
    result = upsert_posting(conn, posting("indeed", "IN9"), now)
    assert result == "repost"
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["status"] == "active"
    recount_reposts(conn)
    assert conn.execute("SELECT repost_count FROM jobs").fetchone()[0] == 1


def test_two_live_same_source_postings_are_not_reposts(conn, now):
    # multi-opening: two live rows of one job in the same run
    assert upsert_posting(conn, posting("indeed", "IN1"), now) == "new"
    assert upsert_posting(conn, posting("indeed", "IN2"), now) == "attached"
    recount_reposts(conn)
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["repost_count"] == 0


def test_same_company_low_title_ratio_is_new(conn, now):
    # token_set_ratio ignores word order, so use genuinely different titles
    assert upsert_posting(conn, posting(title="Python Entwickler"), now) == "new"
    result = upsert_posting(conn, posting(source_id="Z1", title="Verkaufsberater Einzelhandel"), now)
    assert result == "new"
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2


def test_fuzzy_title_match_cross_source_attaches(conn, now):
    # same company + city, title ratio >= 85 via token_set (word reordering)
    assert upsert_posting(conn, posting("arbeitsagentur", "BA1", title="Python Entwickler Backend"), now) == "new"
    result = upsert_posting(conn, posting("indeed", "F1", title="Backend Entwickler Python"), now)
    assert result == "attached"
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["repost_count"] == 0


def test_fuzzy_title_match_same_source_is_repost(conn, now):
    assert upsert_posting(conn, posting("indeed", "IN1", title="Python Entwickler Backend"), now) == "new"
    conn.execute("UPDATE postings SET last_seen_at = ? WHERE source_id = 'IN1'", (_iso(days=1),))
    result = upsert_posting(conn, posting("indeed", "IN2", title="Backend Entwickler Python"), now)
    assert result == "attached"
    recount_reposts(conn)
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["repost_count"] == 1


def test_description_fill_on_seen(conn, now):
    assert upsert_posting(conn, posting(description=""), now) == "new"
    upsert_posting(conn, posting(description="Long enough description text here"), now)
    desc = conn.execute("SELECT description FROM postings").fetchone()[0]
    assert desc == "Long enough description text here"


def test_late_description_reaches_job_and_invalidates_assessment(conn, now):
    long_desc = "x" * 300
    assert upsert_posting(conn, posting(description=""), now) == "new"
    conn.execute(
        "INSERT INTO assessments (job_id, profile_hash, prompt_version, model, result_json, created_at)"
        " VALUES (1, 'p', 1, 'm', '{}', ?)",
        (now,),
    )
    upsert_posting(conn, posting(description=long_desc), now)
    assert conn.execute("SELECT description FROM jobs").fetchone()[0] == long_desc
    assert conn.execute("SELECT COUNT(*) FROM assessments").fetchone()[0] == 0


def test_apply_description_propagates_to_job(conn, now):
    assert upsert_posting(conn, posting(description=""), now) == "new"
    posting_id = conn.execute("SELECT id FROM postings").fetchone()[0]
    text = "y" * 250
    apply_description(conn, posting_id, text)
    assert conn.execute("SELECT description FROM postings WHERE id = ?", (posting_id,)).fetchone()[0] == text
    assert conn.execute("SELECT description FROM jobs").fetchone()[0] == text


def test_mark_gone(conn, now):
    assert upsert_posting(conn, posting(), now) == "new"
    old = _iso(days=30)
    conn.execute("UPDATE postings SET last_seen_at = ? WHERE 1=1", (old,))
    conn.execute("UPDATE jobs SET last_seen_at = ? WHERE 1=1", (old,))
    mark_gone(conn, now, gone_after_days=7, scraper_gone_after_days=45)
    assert conn.execute("SELECT status FROM postings").fetchone()[0] == "gone"
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "gone"