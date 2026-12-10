import json

import httpx
import respx

from stellenradar.config import AppConfig
from stellenradar.notify.discord import notify_new

WEBHOOK = "https://discord.test/api/webhooks/x/y"


def _seed_jobs(conn, n: int) -> None:
    for i in range(n):
        conn.execute(
            """INSERT INTO jobs (fingerprint, title, company, title_norm, company_norm,
                                 first_seen_at, last_seen_at, llm_score, final_score, blocked_reasons)
               VALUES (?, ?, ?, ?, ?, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 90, 88.0, '[]')""",
            (f"fp{i}", f"Job {i}", f"Company {i}", f"job {i}", f"company {i}"),
        )
        conn.execute(
            "INSERT INTO postings (job_id, source, source_kind, source_id, url, title, company, first_seen_at, last_seen_at, raw_json) VALUES (?, 'arbeitsagentur', 'api', ?, 'https://example.com', 't', 'c', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', '{}')",
            (i + 1, f"src{i}"),
        )
    conn.commit()


@respx.mock
def test_twelve_jobs_two_posts(conn):
    _seed_jobs(conn, 12)
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
    notified = notify_new(conn, WEBHOOK, AppConfig())
    assert notified == 12
    assert route.call_count == 2
    first = json.loads(route.calls[0].request.content)
    second = json.loads(route.calls[1].request.content)
    assert len(first["embeds"]) == 10
    assert len(second["embeds"]) == 2
    assert first["username"] == "StellenRadar"
    nulls = conn.execute("SELECT COUNT(*) FROM jobs WHERE notified_at IS NULL").fetchone()[0]
    assert nulls == 0


@respx.mock
def test_second_chunk_failure_leaves_jobs_unnotified(conn):
    _seed_jobs(conn, 12)
    route = respx.post(WEBHOOK)
    route.mock(
        side_effect=[
            httpx.Response(204),
            httpx.Response(500, text="boom"),
        ]
    )
    notified = notify_new(conn, WEBHOOK, AppConfig())
    assert notified == 10
    unnotified = conn.execute("SELECT COUNT(*) FROM jobs WHERE notified_at IS NULL").fetchone()[0]
    assert unnotified == 2


@respx.mock
def test_429_retry(conn):
    _seed_jobs(conn, 1)
    route = respx.post(WEBHOOK)
    route.mock(
        side_effect=[
            httpx.Response(429, json={"retry_after": 0}),
            httpx.Response(204),
        ]
    )
    notified = notify_new(conn, WEBHOOK, AppConfig())
    assert notified == 1
    assert route.call_count == 2


@respx.mock
def test_embed_fields(conn):
    _seed_jobs(conn, 1)
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
    notify_new(conn, WEBHOOK, AppConfig())
    body = json.loads(route.calls[0].request.content)
    embed = body["embeds"][0]
    assert embed["title"].startswith("89 ·") or embed["title"].startswith("88 ·")
    assert embed["color"] == 0x2ECC71
    assert embed["url"] == "https://example.com"
    assert "Company 0" in embed["description"]
    assert embed["footer"]["text"] == "arbeitsagentur"

@respx.mock
def test_negative_retry_after_does_not_crash(conn):
    _seed_jobs(conn, 1)
    route = respx.post(WEBHOOK)
    route.mock(
        side_effect=[
            httpx.Response(429, json={"retry_after": -5}),
            httpx.Response(204),
        ]
    )
    notified = notify_new(conn, WEBHOOK, AppConfig())
    assert notified == 1
    assert route.call_count == 2