import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from stellenradar import db
from stellenradar.pipeline import RunInProgress, claim_run


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_failed_migration_rolls_back_completely(monkeypatch):
    conn = db.connect(":memory:")
    db.migrate(conn)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    bad = "ALTER TABLE jobs ADD COLUMN x INTEGER; SELECT * FROM nope;"
    monkeypatch.setattr(db, "MIGRATIONS", [*db.MIGRATIONS, bad])
    with pytest.raises(sqlite3.OperationalError):
        db.migrate(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == version
    assert "x" not in _columns(conn, "jobs")  # the ALTER before the failing statement is undone
    assert not conn.in_transaction
    monkeypatch.setattr(db, "MIGRATIONS", [*db.MIGRATIONS[:-1], "ALTER TABLE jobs ADD COLUMN x INTEGER;"])
    db.migrate(conn)
    assert "x" in _columns(conn, "jobs")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == version + 1


def test_city_renormalization_migration_updates_city_norm_and_fingerprint(monkeypatch):
    conn = db.connect(":memory:")
    full = db.MIGRATIONS
    last_renormalize = max(i for i, m in enumerate(full) if m is db._renormalize_cities)
    monkeypatch.setattr(db, "MIGRATIONS", full[:last_renormalize])
    db.migrate(conn)
    conn.execute(
        """INSERT INTO jobs (fingerprint, title, company, city, title_norm, company_norm, city_norm,
                             first_seen_at, last_seen_at)
           VALUES ('old', 'T', 'C', 'Weingarten (Baden)', 't', 'c', 'weingarten (baden)', 'x', 'x'),
                  ('old', 'T', 'C', 'Oldenburg (Oldb)', 't', 'c', 'oldenburg (oldb)', 'x', 'x'),
                  ('old', 'T', 'C', 'Coblenz', 't', 'c', 'coblenz', 'x', 'x')"""
    )
    conn.commit()
    monkeypatch.setattr(db, "MIGRATIONS", full)
    db.migrate(conn)
    rows = conn.execute("SELECT city_norm, fingerprint FROM jobs ORDER BY id").fetchall()
    # the latest migration re-applies norm_city: region words (Oldb) and aliases (Coblenz)
    assert [r["city_norm"] for r in rows] == ["weingarten", "oldenburg", "koblenz"]
    assert all(r["fingerprint"] != "old" for r in rows)


def test_claim_run_is_exclusive(conn):
    claim_run(conn)
    with pytest.raises(RunInProgress):
        claim_run(conn)
    assert conn.execute("SELECT COUNT(*) FROM runs WHERE status = 'running'").fetchone()[0] == 1


def test_claim_run_fails_stale_run_first(conn):
    started = (datetime.now(UTC) - timedelta(hours=3)).isoformat(timespec="seconds")
    conn.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (started,))
    conn.commit()
    new_id = claim_run(conn)
    rows = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM runs")}
    assert rows[1] == "failed"
    assert rows[new_id] == "running"
