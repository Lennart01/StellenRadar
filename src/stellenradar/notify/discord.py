"""Discord webhook notifications."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable

import httpx

from ..config import AppConfig
from ..util import utcnow

log = logging.getLogger(__name__)

CHUNK_SIZE = 10


def _embed_for(job: sqlite3.Row, summary: str, sources: list[str]) -> dict:
    final = job["final_score"] or 0.0
    footer = ", ".join(sources)
    if (job["ghost_score"] or 0) >= 50:
        footer += " · ⚠ ghost"
    return {
        "title": f"{final:.0f} · {job['title']}"[:256],
        "url": job["_url"] or "",
        "description": f"**{job['company']}** · {job['city']}\n{summary}"[:4096],
        "color": 0x2ECC71 if final >= 85 else 0xF1C40F,
        "footer": {"text": footer[:256]},
    }


def _select(conn: sqlite3.Connection, cfg: AppConfig) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT j.*,
                  (SELECT p.url FROM postings p WHERE p.job_id = j.id ORDER BY p.id LIMIT 1) AS _url,
                  (SELECT a.result_json FROM assessments a WHERE a.job_id = j.id AND a.error IS NULL
                     ORDER BY a.created_at DESC LIMIT 1) AS _assessment
           FROM jobs j
           WHERE j.status = 'active' AND j.hidden = 0 AND j.blocked_reasons = '[]'
             AND j.llm_score IS NOT NULL AND j.notified_at IS NULL
             AND j.final_score >= ?
           ORDER BY j.final_score DESC
           LIMIT ?""",
        (cfg.notify.min_score, cfg.notify.max_per_run),
    ).fetchall()


def _post_chunk(client: httpx.Client, webhook_url: str, embeds: list[dict]) -> bool:
    if not embeds:
        return False
    payload = {"username": "StellenRadar", "embeds": embeds}
    for attempt in range(2):
        try:
            resp = client.post(webhook_url, json=payload)
        except httpx.HTTPError as exc:
            log.warning("discord post failed: %r", exc)
            return False
        if resp.status_code == 429 and attempt == 0:
            try:
                retry_after = float(resp.json().get("retry_after", 1))
            except (ValueError, AttributeError):
                retry_after = 1.0
            time.sleep(max(0.0, min(retry_after, 10)))
            continue
        if 200 <= resp.status_code < 300:
            return True
        log.warning("discord post returned %s: %s", resp.status_code, resp.text[:200])
        return False
    return False


def notify_new(
    conn: sqlite3.Connection,
    webhook_url: str,
    cfg: AppConfig,
    on_progress: Callable[[int, int], None] | None = None,
) -> int:
    """Notify about new high-scoring jobs. Returns the number notified.

    `on_progress(done, total)` is invoked after each chunk posts, so a long
    notification batch can report progress.
    """
    rows = _select(conn, cfg)
    if not rows:
        return 0

    summaries = []
    for row in rows:
        summary = ""
        if row["_assessment"]:
            try:
                summary = json.loads(row["_assessment"]).get("summary", "")
            except (ValueError, TypeError):
                summary = ""
        summaries.append(summary)

    notified = 0
    done = 0
    with httpx.Client(timeout=30) as client:
        for start in range(0, len(rows), CHUNK_SIZE):
            chunk = rows[start : start + CHUNK_SIZE]
            embeds = []
            for row, summary in zip(chunk, summaries[start : start + CHUNK_SIZE]):
                sources = [
                    r["source"]
                    for r in conn.execute(
                        "SELECT DISTINCT source FROM postings WHERE job_id = ?", (row["id"],)
                    ).fetchall()
                ]
                embed = _embed_for(row, summary, sources)
                embeds.append(embed)
            if _post_chunk(client, webhook_url, embeds):
                now = utcnow()
                for row in chunk:
                    conn.execute("UPDATE jobs SET notified_at = ? WHERE id = ?", (now, row["id"]))
                # commit per chunk: a later failure must not re-notify already-posted jobs
                conn.commit()
                notified += len(chunk)
            done += len(chunk)
            if on_progress is not None:
                on_progress(min(done, len(rows)), len(rows))
    return notified


def notify_notice(webhook_url: str, title: str, description: str) -> bool:
    """Post one plain notice embed (operational alerts, not job matches)."""
    embed = {"title": title, "description": description, "color": 0xE67E22}
    with httpx.Client(timeout=30) as client:
        return _post_chunk(client, webhook_url, [embed])


def notify_test(webhook_url: str) -> bool:
    """Post one test embed; used by `stellenradar notify-test`."""
    embed = {
        "title": "StellenRadar test",
        "description": "Webhook configured correctly. 🎯",
        "color": 0x2ECC71,
    }
    with httpx.Client(timeout=30) as client:
        return _post_chunk(client, webhook_url, [embed])