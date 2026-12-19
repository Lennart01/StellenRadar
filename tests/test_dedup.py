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
    assert upsert_posting(conn, posting("arbeitsagentur", "BA1"), now) == "new"
    conn.execute("UPDATE postings SET last_seen_at = ? WHERE source_id = 'BA1'", (_iso(days=1),))
    result = upsert_posting(conn, posting("arbeitsagentur", "BA2"), now)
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


def test_subset_title_is_a_different_job(conn, now):
    # token_set_ratio scores "redakteur" vs "redakteur sport" at 100; with empty
    # descriptions only the title decides, so the sport desk must stay separate.
    assert upsert_posting(conn, posting(title="Redakteur (m/w/d)"), now) == "new"
    result = upsert_posting(conn, posting(source_id="Z2", title="Redakteur Sport (m/w/d)"), now)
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
    assert upsert_posting(conn, posting("arbeitsagentur", "BA1", title="Python Entwickler Backend"), now) == "new"
    conn.execute("UPDATE postings SET last_seen_at = ? WHERE source_id = 'BA1'", (_iso(days=1),))
    result = upsert_posting(conn, posting("arbeitsagentur", "BA2", title="Backend Entwickler Python"), now)
    assert result == "attached"
    recount_reposts(conn)
    job = conn.execute("SELECT * FROM jobs").fetchone()
    assert job["repost_count"] == 1


def test_scraper_absence_is_not_repost_evidence(conn, now):
    # indeed only searches a recent window: dropping out of it is not a takedown
    assert upsert_posting(conn, posting("indeed", "IN1"), now) == "new"
    conn.execute("UPDATE postings SET status = 'gone', last_seen_at = ?", (_iso(days=50),))
    conn.execute("UPDATE jobs SET status = 'active'")
    assert upsert_posting(conn, posting("arbeitsagentur", "BA1"), now) == "attached"
    recount_reposts(conn)
    assert conn.execute("SELECT repost_count FROM jobs").fetchone()[0] == 0


def test_two_scraper_postings_of_one_source_are_not_reposts(conn, now):
    assert upsert_posting(conn, posting("indeed", "IN1"), now) == "new"
    conn.execute("UPDATE postings SET last_seen_at = ? WHERE source_id = 'IN1'", (_iso(days=1),))
    assert upsert_posting(conn, posting("indeed", "IN2"), now) == "attached"
    recount_reposts(conn)
    assert conn.execute("SELECT repost_count FROM jobs").fetchone()[0] == 0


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
    mark_gone(
        conn,
        now,
        gone_after_days=7,
        scraper_gone_after_days=45,
        healthy_sources={"arbeitsagentur"},
        complete_sources={"arbeitsagentur"},
    )
    assert conn.execute("SELECT status FROM postings").fetchone()[0] == "gone"
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "gone"


def test_apply_description_purges_failed_assessments(conn, now):
    long_desc = "x" * 300
    assert upsert_posting(conn, posting(description=""), now) == "new"
    job_id = conn.execute("SELECT id FROM jobs").fetchone()[0]
    conn.execute(
        "INSERT INTO assessments (job_id, profile_hash, prompt_version, model, error, created_at)"
        " VALUES (?, 'p', 1, 'm', 'boom', ?)",
        (job_id, now),
    )
    conn.commit()
    posting_id = conn.execute("SELECT id FROM postings").fetchone()[0]
    apply_description(conn, posting_id, long_desc)
    # a title-only assessment must not survive the real description, not even
    # a failed one
    assert conn.execute("SELECT COUNT(*) FROM assessments").fetchone()[0] == 0

def test_seen_refreshes_raw_and_posted_at_but_never_wipes_them(conn, now):
    from datetime import date

    first = posting(raw={"v": 1}, posted_at=date(2026, 1, 5))
    assert upsert_posting(conn, first, now) == "new"
    # re-publish: BA sends fresh raw data and a new first-publication date
    assert upsert_posting(conn, posting(raw={"v": 2}, posted_at=date(2026, 3, 1)), now) == "seen"
    row = conn.execute("SELECT raw_json, posted_at FROM postings").fetchone()
    assert row["raw_json"] == '{"v": 2}'
    assert row["posted_at"] == "2026-03-01"
    # scrapers without raw data/date must keep what is stored
    assert upsert_posting(conn, posting(), now) == "seen"
    row = conn.execute("SELECT raw_json, posted_at FROM postings").fetchone()
    assert row["raw_json"] == '{"v": 2}'
    assert row["posted_at"] == "2026-03-01"



def test_replacing_the_description_invalidates_assessments_at_any_length(conn, now):
    upsert_posting(conn, posting(description="x" * 300), now)
    conn.execute(
        "INSERT INTO assessments (job_id, profile_hash, prompt_version, model, result_json, created_at)"
        " VALUES (1, 'p', 1, 'm', '{}', ?)",
        (now,),
    )
    # a second portal brings a longer text for the same job (both already past the minimum length)
    upsert_posting(conn, posting("indeed", "IN1", description="x" * 600), now)
    assert conn.execute("SELECT length(description) FROM jobs").fetchone()[0] == 600
    assert conn.execute("SELECT COUNT(*) FROM assessments").fetchone()[0] == 0
