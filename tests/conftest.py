"""Shared test fixtures."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from stellenradar import db


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = db.connect(":memory:")
    db.migrate(c)
    yield c
    c.close()


def iso(days: int = 0, hours: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


@pytest.fixture
def now() -> str:
    return iso()