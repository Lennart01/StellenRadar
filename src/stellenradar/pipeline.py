"""The ingest pipeline: fetch, dedup, ghost tracking, scoring, LLM, notify."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

from . import util
from .config import AppConfig, Settings
from .dedup import upsert_posting
from .ghost import mark_gone, recount_reposts, update_ghosts
from .matching.score import rescore
from .profile import Profile
from .sources import build_sources, make_http_client
from .sources.arbeitsagentur import ArbeitsagenturSource
from .sources.linkedin import LinkedInSource
from .util import utcnow

log = logging.getLogger(__name__)

RUN_STALE_HOURS = 2


class RunInProgress(RuntimeError):
    pass


class ProfileMissing(RuntimeError):
    pass


def _has_running(conn: sqlite3.Connection) -> bool:
    cutoff = (datetime.now(UTC) - timedelta(hours=RUN_STALE_HOURS)).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT id FROM runs WHERE status = 'running' AND started_at > ?", (cutoff,)
    ).fetchone()
    return row is not None


def run_once(
    settings: Settings,
    cfg: AppConfig,
    profile: Profile | None,
    *,
    only_sources: set[str] | None = None,
    use_llm: bool = True,
) -> int:
    """Run one full ingest cycle. Returns the run id."""
    conn = util.get_conn(settings)

    if _has_running(conn):
        raise RunInProgress("a run is already in progress")

    started = utcnow()
    cur = conn.execute("INSERT INTO runs (started_at, status) VALUES (?, 'running')", (started,))
    run_id = cur.lastrowid
    conn.commit()
    seen_at = utcnow()  # one timestamp for the whole run: liveness is comparable

    if profile is None:
        conn.execute(
            """UPDATE runs SET finished_at = ?, status = 'failed', errors_json = ? WHERE id = ?""",
            (
                utcnow(),
                json.dumps(
                    {"fatal": "profile.yaml missing: create it via /profile or `stellenradar profile init`"}
                ),
                run_id,
            ),
        )
        conn.commit()
        conn.close()
        raise ProfileMissing("profile.yaml missing: create it via /profile or `stellenradar profile init`")

    stats = {"new": 0, "attached": 0, "repost": 0, "seen": 0, "blocked": 0, "assessed": 0, "notified": 0}
    per_source: dict[str, dict] = {}
    errors: dict[str, str] = {}
    try:
        client = make_http_client()

        def has_description(source_id: str) -> bool:
            row = conn.execute(
                "SELECT 1 FROM postings WHERE source = 'arbeitsagentur' AND source_id = ? AND description != ''",
                (source_id,),
            ).fetchone()
            return row is not None

        sources = build_sources(cfg, settings, client, has_description=has_description)
        if only_sources is not None:
            sources = [s for s in sources if s.name in only_sources]

        ba_source = next((s for s in sources if isinstance(s, ArbeitsagenturSource)), None)
        linkedin_source = next((s for s in sources if isinstance(s, LinkedInSource)), None)

        for source in sources:
            counts = {"new": 0, "attached": 0, "repost": 0, "seen": 0}
            postings = []
            try:
                # Iterate without list(): an exception mid-generator must not
                # discard the postings already collected.
                postings.extend(source.fetch(profile))
            except Exception as exc:  # noqa: BLE001 - keep partial results, record the failure
                errors[source.name] = repr(exc)
                log.warning("source %s failed after %d postings: %r", source.name, len(postings), exc)
            try:
                if ba_source is not None and source is ba_source and postings:
                    ba_source.enrich_descriptions(postings)
                conn.execute("BEGIN")
                for posting in postings:
                    result = upsert_posting(conn, posting, seen_at)
                    counts[result] += 1
                    stats[result] += 1
                conn.commit()
            except Exception as exc:  # noqa: BLE001
                if conn.in_transaction:
                    conn.rollback()
                errors[source.name] = "; ".join(filter(None, [errors.get(source.name), repr(exc)]))
                log.warning("source %s upsert failed: %r", source.name, exc)
            report = getattr(source, "report", None)
            entry = {**counts}
            if report is not None:
                entry["fetched"] = report.fetched
                entry["yielded"] = report.yielded
                entry["warnings"] = report.warnings
                if report.errors:
                    errors[source.name] = "; ".join(
                        filter(None, [errors.get(source.name), "; ".join(report.errors)])
                    )
                elif report.fetched == 0:
                    entry.setdefault("warnings", []).append("0 items fetched")
            per_source[source.name] = entry

        if linkedin_source is not None:
            try:
                linkedin_source.enrich_pending(conn, seen_at)
            except Exception as exc:  # noqa: BLE001 - description enrichment is best-effort
                errors["linkedin_details"] = repr(exc)
                log.warning("linkedin description enrichment failed: %r", exc)
            if linkedin_source.report.warnings:
                entry = per_source.setdefault("linkedin", {})
                entry["warnings"] = linkedin_source.report.warnings

        before_reposts = conn.execute("SELECT COALESCE(SUM(repost_count), 0) FROM jobs").fetchone()[0]
        recount_reposts(conn)
        after_reposts = conn.execute("SELECT COALESCE(SUM(repost_count), 0) FROM jobs").fetchone()[0]
        stats["repost"] = after_reposts - before_reposts

        mark_gone(conn, seen_at, cfg.ghost.gone_after_days, cfg.ghost.scraper_gone_after_days)
        update_ghosts(conn)
        conn.commit()

        cv_text = util.read_cv_text(settings)
        rescore(conn, profile, cv_text, cfg)
        stats["blocked"] = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status = 'active' AND blocked_reasons != '[]'"
        ).fetchone()[0]
        conn.commit()

        if use_llm and cfg.llm.enabled and settings.LLM_BASE_URL and settings.LLM_MODEL:
            from .llm.assess import assess_pending
            from .llm.client import LLMClient

            try:
                llm_client = LLMClient(settings, cfg)
                stats["assessed"] = assess_pending(conn, llm_client, profile, cv_text, cfg)
            except Exception as exc:  # noqa: BLE001
                errors["llm"] = repr(exc)
                log.warning("LLM assessment failed: %r", exc)
        else:
            log.info("LLM disabled: LLM_BASE_URL/LLM_MODEL not set")

        if settings.DISCORD_WEBHOOK_URL:
            from .notify.discord import notify_new

            try:
                stats["notified"] = notify_new(conn, settings.DISCORD_WEBHOOK_URL, cfg)
            except Exception as exc:  # noqa: BLE001
                errors["discord"] = repr(exc)
                log.warning("discord notify failed: %r", exc)

        status = "partial" if errors else "ok"
        conn.execute(
            """UPDATE runs SET finished_at = ?, status = ?, stats_json = ?, errors_json = ? WHERE id = ?""",
            (utcnow(), status, json.dumps({**stats, "per_source": per_source}), json.dumps(errors), run_id),
        )
        conn.commit()
    except BaseException:
        # BaseException: KeyboardInterrupt must not leave a 'running' row that
        # blocks runs for RUN_STALE_HOURS.
        conn.execute(
            """UPDATE runs SET finished_at = ?, status = 'failed', errors_json = ? WHERE id = ?""",
            (utcnow(), json.dumps({"fatal": "exception outside source loop"}), run_id),
        )
        conn.commit()
        raise
    finally:
        conn.close()
    return run_id