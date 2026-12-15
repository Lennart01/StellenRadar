"""The ingest pipeline: fetch, dedup, ghost tracking, scoring, LLM, notify."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

import httpx

from . import progress, util
from .config import AppConfig, Settings
from .dedup import upsert_posting
from .geo import SearchArea
from .ghost import mark_gone, recount_reposts, update_ghosts
from .matching.score import rescore
from .profile import Profile, effective_searches
from .sources import build_sources, make_http_client
from .sources.arbeitsagentur import ArbeitsagenturSource
from .sources.karriere_bw import KarriereBwSource
from .sources.linkedin import LinkedInSource
from .sources.stellenanzeigen import StellenanzeigenSource
from .sources.xing import XingSource
from .util import utcnow

log = logging.getLogger(__name__)

RUN_STALE_HOURS = 2


class RunInProgress(RuntimeError):
    pass


class ProfileMissing(RuntimeError):
    pass


def claim_run(conn: sqlite3.Connection) -> int:
    """Insert a 'running' run row and return its id; raise RunInProgress if one is active.

    A run that has been 'running' for more than RUN_STALE_HOURS is failed first.
    The partial unique index runs_single_running makes the claim atomic across processes.
    """
    now = datetime.now(UTC)
    cutoff = (now - timedelta(hours=RUN_STALE_HOURS)).isoformat(timespec="seconds")
    conn.execute(
        "UPDATE runs SET status = 'failed', finished_at = ?, errors_json = ? "
        "WHERE status = 'running' AND started_at <= ?",
        (
            now.isoformat(timespec="seconds"),
            json.dumps({"fatal": f"stale: no finish within {RUN_STALE_HOURS}h"}),
            cutoff,
        ),
    )
    # commit the stale-fail on its own: an IntegrityError below must not roll it back
    conn.commit()
    try:
        cur = conn.execute(
            "INSERT INTO runs (started_at, status) VALUES (?, 'running')",
            (now.isoformat(timespec="seconds"),),
        )
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise RunInProgress("a run is already in progress") from exc
    conn.commit()
    assert cur.lastrowid is not None
    # A claimed run that never executes run_once (e.g. profile load fails) must
    # not leave a stale panel behind: start clean.
    progress.finish()
    return cur.lastrowid


def fail_orphaned_runs(conn: sqlite3.Connection) -> int:
    """Fail every 'running' run; for server startup, when no run can still be active."""
    cur = conn.execute(
        "UPDATE runs SET status = 'failed', finished_at = ?, errors_json = ? WHERE status = 'running'",
        (utcnow(), json.dumps({"fatal": "orphaned: the server restarted while this run was active"})),
    )
    conn.commit()
    return cur.rowcount


def fail_run(conn: sqlite3.Connection, run_id: int, errors: dict, stats: dict | None = None) -> None:
    conn.execute(
        "UPDATE runs SET finished_at = ?, status = 'failed', errors_json = ?, "
        "stats_json = COALESCE(?, stats_json) WHERE id = ?",
        (utcnow(), json.dumps(errors), json.dumps(stats) if stats is not None else None, run_id),
    )
    conn.commit()


def run_once(
    settings: Settings,
    cfg: AppConfig,
    profile: Profile | None,
    *,
    only_sources: set[str] | None = None,
    use_llm: bool = True,
    run_id: int | None = None,
) -> int:
    """Run one full ingest cycle. Returns the run id.

    `run_id` is a run already claimed with claim_run (the web UI claims in the
    request thread); None claims one here.

    Progress of the active run is published in the in-memory registry
    (stellenradar.progress) phase by phase; the Runs page polls it.
    """
    conn = util.get_conn(settings)

    if run_id is None:
        try:
            run_id = claim_run(conn)
        except BaseException:
            conn.close()
            raise
    seen_at = utcnow()  # one timestamp for the whole run: liveness is comparable
    progress.begin(run_id, seen_at)

    if profile is None:
        message = "profile.yaml missing: create it via /profile or `stellenradar profile init`"
        fail_run(conn, run_id, {"fatal": message})
        conn.close()
        raise ProfileMissing(message)

    # A profile that yields no search (empty/typo'd target_titles or locations, or a
    # key pydantic dropped as unknown) must not crawl nothing: every source would
    # report "healthy" with zero results and mark_gone would age out the whole DB.
    if not effective_searches(profile):
        message = (
            "profile yields no searches: set target_titles and locations "
            "(or remote: remote_only for Germany-wide remote searches)"
        )
        fail_run(conn, run_id, {"fatal": message})
        conn.close()
        raise ProfileMissing(message)

    # "repost" is the repost_count delta from recount_reposts (set below); upsert-level
    # reactivations are counted separately as "repost_events".
    stats = {
        "new": 0,
        "attached": 0,
        "repost": 0,
        "repost_events": 0,
        "seen": 0,
        "blocked": 0,
        "assessed": 0,
        "notified": 0,
    }
    per_source: dict[str, dict] = {}
    errors: dict[str, str] = {}
    # an unknown profile location silently narrows every source's area filter: say so
    area_warnings = SearchArea.from_profile(profile).warnings()
    if area_warnings:
        errors["profile"] = "; ".join(area_warnings)
    client: httpx.Client | None = None
    try:
        client = make_http_client()

        def detail_attempts(source: str, source_id: str) -> int | None:
            """None: stored with a description (no fetch needed); else stored attempts (0 if unstored)."""
            row = conn.execute(
                "SELECT description, desc_attempts FROM postings WHERE source = ? AND source_id = ?",
                (source, source_id),
            ).fetchone()
            if row is None:
                return 0
            return None if row["description"] else row["desc_attempts"]

        sources = build_sources(cfg, settings, client, detail_attempts=detail_attempts)
        if only_sources is not None:
            sources = [s for s in sources if s.name in only_sources]
            unknown = only_sources - {s.name for s in sources}
            if unknown:
                errors["sources"] = "unknown or disabled source(s): " + ", ".join(sorted(unknown))
        progress.total(run_id, "fetch", len(sources))
        for source in sources:
            progress.add_item(run_id, "fetch", source.name, progress.PENDING)

        ba_source = next((s for s in sources if isinstance(s, ArbeitsagenturSource)), None)
        karriere_source = next((s for s in sources if isinstance(s, KarriereBwSource)), None)
        # Sources that crawled without error this run: only their postings may become gone.
        healthy: set[str] = set()

        cv_text = util.read_cv_text(settings)
        for source in sources:
            counts = {"new": 0, "attached": 0, "repost": 0, "seen": 0}
            postings = []
            fetch_failed = False
            progress.add_item(run_id, "fetch", source.name, progress.RUNNING)
            try:
                # Iterate without list(): an exception mid-generator must not
                # discard the postings already collected.
                postings.extend(source.fetch(profile))
            except Exception as exc:  # noqa: BLE001 - keep partial results, record the failure
                fetch_failed = True
                errors[source.name] = repr(exc)
                log.warning("source %s failed after %d postings: %r", source.name, len(postings), exc)
            progress.add_item(
                run_id,
                "fetch",
                source.name,
                progress.FAILED if fetch_failed else progress.DONE,
                detail=str(len(postings)),
                error=errors.get(source.name, "") if fetch_failed else "",
            )
            failed_details: list[str] = []
            try:
                if ba_source is not None and source is ba_source and postings:
                    ba_source.enrich_descriptions(postings)
                    failed_details = ba_source.failed_details
                if karriere_source is not None and source is karriere_source and postings:
                    karriere_source.enrich_descriptions(postings)
                    failed_details = karriere_source.failed_details
                conn.execute("BEGIN")
                for posting in postings:
                    result = upsert_posting(conn, posting, seen_at)
                    counts[result] += 1
                    if result == "repost":
                        stats["repost_events"] += 1
                    else:
                        stats[result] += 1
                for source_id in failed_details:
                    conn.execute(
                        "UPDATE postings SET desc_attempts = desc_attempts + 1 WHERE source = ? AND source_id = ?",
                        (source.name, source_id),
                    )
                conn.commit()
                # Block and score immediately after the commit: a crash or restart
                # before the final rescore must not leave visible, unscored jobs.
                if postings:
                    rescore(conn, profile, cv_text, cfg)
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
                elif report.fetched == 0 and not errors.get(source.name):
                    entry.setdefault("warnings", []).append("0 items fetched")
                elif report.fetched > 0 and report.yielded == 0:
                    entry.setdefault("warnings", []).append(
                        f"{report.fetched} items fetched but 0 yielded (parser or filter dropped all)"
                    )
            per_source[source.name] = entry
            # The fetch item's final state: a source that recorded errors (fetch,
            # report or upsert) is failed; the generator's own exception already
            # set errors[source.name], report errors merge in above.
            progress.add_item(
                run_id,
                "fetch",
                source.name,
                progress.FAILED if errors.get(source.name) else progress.DONE,
                detail=str(len(postings)),
                error=errors.get(source.name, ""),
            )
            # A truncated crawl proves nothing about postings it did not reach.
            if not errors.get(source.name) and not getattr(report, "truncated", False):
                if report is not None and report.yielded == 0:
                    # A source that ran without error but yielded nothing proves nothing
                    # either: only a profile that yields no searches can reach the network
                    # this way, and treating it as healthy would let mark_gone age out
                    # the whole DB on one profile typo (C1).
                    entry.setdefault("warnings", []).append(
                        "0 postings yielded: source not treated as evidence of absence"
                    )
                    log.warning(
                        "source %s yielded 0 postings; excluded from healthy (no mark_gone evidence)",
                        source.name,
                    )
                else:
                    # JobSpy stores the site name ("indeed") as the posting source.
                    healthy.update(cfg.sources.jobspy.sites if source.name == "jobspy" else {source.name})

        # Description enrichment (LinkedIn/stellenanzeigen/Xing). Each scraper
        # reports its own pending total through its SourceReport; the step shows
        # the summed fraction across scrapers.
        scrapers = [s for s in sources if isinstance(s, LinkedInSource | StellenanzeigenSource | XingSource)]
        desc_failed = False
        if scrapers:
            for scraper in scrapers:
                if scraper.report is not None:
                    scraper.report.progress_run_id = run_id
                    scraper.report.progress_step = "descriptions"
                try:
                    scraper.enrich_pending(conn, seen_at)
                except Exception as exc:  # noqa: BLE001 - description enrichment is best-effort
                    desc_failed = True
                    errors[f"{scraper.name}_details"] = repr(exc)
                    log.warning("%s description enrichment failed: %r", scraper.name, exc)
                if scraper.report.warnings:
                    # report.warnings already holds the fetch-time warnings (same list as per_source's).
                    per_source.setdefault(scraper.name, {})["warnings"] = list(scraper.report.warnings)
            step = progress.step(run_id, "descriptions")
            if step is not None:
                if desc_failed:
                    step.state = progress.FAILED
                    step.error = "; ".join(
                        errors[f"{s.name}_details"] for s in scrapers if f"{s.name}_details" in errors
                    )
                else:
                    step.state = progress.DONE
                    if step.total == 0:
                        step.total = None  # nothing was pending: no fraction to show

        progress.mark_running(run_id, "ghost")
        before_reposts = conn.execute("SELECT COALESCE(SUM(repost_count), 0) FROM jobs").fetchone()[0]
        recount_reposts(conn)
        after_reposts = conn.execute("SELECT COALESCE(SUM(repost_count), 0) FROM jobs").fetchone()[0]
        stats["repost"] = after_reposts - before_reposts

        mark_gone(conn, seen_at, cfg.ghost.gone_after_days, cfg.ghost.scraper_gone_after_days, healthy)
        update_ghosts(conn)
        conn.commit()

        rescore(conn, profile, cv_text, cfg)

        stats["blocked"] = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status = 'active' AND blocked_reasons != '[]'"
        ).fetchone()[0]
        conn.commit()

        llm_client = None
        if use_llm and cfg.llm.enabled and settings.LLM_BASE_URL and settings.LLM_MODEL:
            from .llm.assess import assess_pending
            from .llm.client import LLMClient

            try:
                llm_client = LLMClient(settings, cfg)

                def _assess_done(job_id: int, ok: bool) -> None:
                    step = progress.step(run_id, "assess")
                    if step is not None:
                        if step.total is None:
                            step.total = step.done + 1
                        step.done += 1

                stats["assessed"] = assess_pending(conn, llm_client, profile, cv_text, cfg, _assess_done)
            except Exception as exc:  # noqa: BLE001
                errors["llm"] = repr(exc)
                log.warning("LLM assessment failed: %r", exc)
            step = progress.step(run_id, "assess")
            if step is not None:
                if "llm" in errors:
                    step.state = progress.FAILED
                    step.error = errors["llm"]
                else:
                    step.state = progress.DONE
                    if step.total == 0:
                        step.total = None  # nothing to assess: no fraction to show
        else:
            progress.skip(run_id, "assess")
            log.info("LLM disabled: LLM_BASE_URL/LLM_MODEL not set")

        if cfg.kununu.enabled:
            from .kununu import enrich_companies

            try:
                kununu_report = enrich_companies(
                    conn,
                    settings.FLARESOLVERR_URL,
                    cfg.kununu,
                    on_progress=lambda done, total: progress.set_progress(run_id, "kununu", done, total),
                )
                stats["kununu"] = kununu_report.looked_up
                if kununu_report.errors:
                    errors["kununu"] = "; ".join(kununu_report.errors)
            except Exception as exc:  # noqa: BLE001 - enrichment is best-effort
                errors["kununu"] = repr(exc)
                log.warning("kununu enrichment failed: %r", exc)
            step = progress.step(run_id, "kununu")
            if step is not None:
                if "kununu" in errors:
                    step.state = progress.FAILED
                    step.error = errors["kununu"]
                else:
                    step.state = progress.DONE
                    if step.total == 0:
                        step.total = None  # nothing to look up: no fraction to show
            if llm_client is not None:
                from .llm.salary import estimate_pending

                try:

                    def _salary_done(job_id: int, ok: bool) -> None:
                        step = progress.step(run_id, "salary")
                        if step is not None:
                            if step.total is None:
                                step.total = step.done + 1
                            step.done += 1

                    stats["salary_estimated"] = estimate_pending(conn, llm_client, cfg, _salary_done)
                except Exception as exc:  # noqa: BLE001
                    errors["salary"] = repr(exc)
                    log.warning("salary estimation failed: %r", exc)
                step = progress.step(run_id, "salary")
                if step is not None:
                    if "salary" in errors:
                        step.state = progress.FAILED
                        step.error = errors["salary"]
                    else:
                        step.state = progress.DONE
                        if step.total == 0:
                            step.total = None
        else:
            progress.skip(run_id, "kununu")
            progress.skip(run_id, "salary")

        if settings.DISCORD_WEBHOOK_URL:
            from .notify.discord import notify_new

            try:
                stats["notified"] = notify_new(
                    conn,
                    settings.DISCORD_WEBHOOK_URL,
                    cfg,
                    on_progress=lambda done, total: progress.set_progress(run_id, "notify", done, total),
                )
            except Exception as exc:  # noqa: BLE001
                errors["discord"] = repr(exc)
                log.warning("discord notify failed: %r", exc)
            step = progress.step(run_id, "notify")
            if step is not None:
                if "discord" in errors:
                    step.state = progress.FAILED
                    step.error = errors["discord"]
                else:
                    step.state = progress.DONE
                    if step.total == 0:
                        step.total = None
        else:
            progress.skip(run_id, "notify")

        status = "partial" if errors else "ok"
        conn.execute(
            """UPDATE runs SET finished_at = ?, status = ?, stats_json = ?, errors_json = ? WHERE id = ?""",
            (utcnow(), status, json.dumps({**stats, "per_source": per_source}), json.dumps(errors), run_id),
        )
        conn.commit()
    except BaseException as exc:
        # BaseException: KeyboardInterrupt must not leave a 'running' row that
        # blocks runs for RUN_STALE_HOURS.
        if conn.in_transaction:
            conn.rollback()
        fail_run(conn, run_id, {**errors, "fatal": repr(exc)}, {**stats, "per_source": per_source})
        raise
    finally:
        if client is not None:
            client.close()
        conn.close()
        progress.finish()
    return run_id