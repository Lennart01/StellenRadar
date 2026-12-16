"""FastAPI web UI with HTMX partials and APScheduler integration."""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt

from .. import cli, db, kununu, progress, util
from ..config import Settings
from ..matching.score import profile_hash, rescore
from ..models import MIN_DESCRIPTION_CHARS
from ..pipeline import ProfileMissing, RunInProgress, claim_run, fail_orphaned_runs, fail_run, run_once
from ..profile import MAX_RADIUS_KM, Profile

log = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"
STAGES = ("interested", "applied", "interview", "offer", "rejected", "withdrawn")
PAGE_SIZE = 50
MAX_PAGE = 10_000

_md = MarkdownIt("commonmark", {"html": False})

MAX_CV_BYTES = 10 * 1024 * 1024


def render_md(text: str) -> str:
    return _md.render(text or "")


def _llm_configured(settings: Settings) -> bool:
    return bool(settings.LLM_BASE_URL and settings.LLM_MODEL)


def _open_days(row: sqlite3.Row) -> int:
    starts = [
        dt for dt in (util.parse_iso(row["first_seen_at"]), util.parse_iso(row["first_posted_at"])) if dt is not None
    ]
    if not starts:
        return 0
    return max(0, (datetime.now(UTC) - min(starts)).days)


def _job_rows(conn: sqlite3.Connection, filters: dict) -> tuple[list[sqlite3.Row], int]:
    where = []
    params: list[object] = []
    if filters["status"] == "active":
        where.append("j.status = 'active'")
    elif filters["status"] == "gone":
        where.append("j.status = 'gone'")
    if not filters["show_hidden"]:
        where.append("j.hidden = 0")
    if not filters["show_blocked"]:
        where.append("j.blocked_reasons = '[]'")
    if not filters["show_ghost"]:
        where.append("j.ghost_score < 50")
    if filters["q"]:
        # escape LIKE wildcards so a query of "%" or "_" matches literally
        escaped = filters["q"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("(j.title || ' ' || j.company) LIKE ? ESCAPE '\\'")
        params.append(f"%{escaped}%")
    if filters["min_score"] is not None:
        where.append("COALESCE(j.final_score, j.keyword_score, 0) >= ?")
        params.append(filters["min_score"])
    if filters["source"]:
        where.append("EXISTS (SELECT 1 FROM postings p WHERE p.job_id = j.id AND p.source = ?)")
        params.append(filters["source"])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    # Score sort: LLM-rated jobs first (final_score is the LLM's fit score),
    # then unrated jobs by keyword score. Ties break on id so pagination is
    # deterministic. Newest sort: first_posted_at (when the employer posted
    # it), jobs without a posted date last, then last_seen_at, then id.
    if filters["sort"] == "score":
        order = (
            "(j.llm_score IS NOT NULL) DESC, "
            "COALESCE(j.final_score, 0) DESC, "
            "COALESCE(j.keyword_score, 0) DESC, "
            "j.id ASC"
        )
    else:
        order = (
            "(j.first_posted_at IS NOT NULL) DESC, "
            "j.first_posted_at DESC, "
            "j.last_seen_at DESC, "
            "j.id ASC"
        )

    count_sql = f"SELECT COUNT(*) FROM jobs j {where_sql}"
    total = conn.execute(count_sql, params).fetchone()[0]
    sql = f"""
        SELECT j.*,
               (SELECT group_concat(DISTINCT p.source) FROM postings p WHERE p.job_id = j.id) AS _sources,
               a.stage AS _stage,
               k.slug AS kununu_slug, k.country AS kununu_country, k.score AS kununu_score,
               k.reviews AS kununu_reviews,
               s.estimate_eur AS salary_estimate, s.low_eur AS salary_low, s.high_eur AS salary_high,
               s.kununu_role AS salary_role
        FROM jobs j
        LEFT JOIN applications a ON a.job_id = j.id
        LEFT JOIN kununu_companies k ON k.company_norm = j.company_norm
        LEFT JOIN salary_estimates s ON s.job_id = j.id
        {where_sql}
        ORDER BY {order}
        LIMIT ? OFFSET ?
    """
    rows = conn.execute(sql, params + [PAGE_SIZE, (filters["page"] - 1) * PAGE_SIZE]).fetchall()
    enriched = []
    for row in rows:
        row_sources = (row["_sources"] or "").split(",") if row["_sources"] else []
        ghost_reasons = []
        try:
            ghost_reasons = json.loads(row["ghost_reasons"] or "[]")
        except ValueError:
            pass
        blocked = []
        try:
            blocked = json.loads(row["blocked_reasons"] or "[]")
        except ValueError:
            pass
        enriched.append(
            {
                **dict(row),
                "sources": row_sources,
                "stage": row["_stage"],
                "open_days": _open_days(row),
                "ghost_reasons_text": ", ".join(ghost_reasons),
                "blocked_reasons": blocked,
            }
        )
    return enriched, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)


def _parse_filters(request: Request) -> dict:
    qs = request.query_params
    def flag(name: str) -> bool:
        return any(v in ("1", "on", "true") for v in qs.getlist(name))
    min_score_raw = qs.get("min_score", "")
    min_score = None
    if min_score_raw.strip():
        try:
            min_score = float(min_score_raw)
            if not math.isfinite(min_score):
                min_score = None
        except ValueError:
            min_score = None
    return {
        "q": qs.get("q", ""),
        "min_score": min_score,
        "source": qs.get("source", ""),
        "status": qs.get("status", "active"),
        "show_blocked": flag("show_blocked"),
        "show_ghost": "show_ghost" not in qs or flag("show_ghost"),
        "show_hidden": flag("show_hidden"),
        "sort": qs.get("sort", "score"),
        "page": _parse_page(qs.get("page")),
    }


def _parse_page(raw: str | None) -> int:
    """Page number from a query param; invalid or out-of-range input clamps to 1."""
    try:
        page = int(raw or "1")
    except ValueError:
        return 1
    return min(max(page, 1), MAX_PAGE)


def _assessment_for(conn: sqlite3.Connection, job_id: int, profile: Profile | None, cv_text: str) -> tuple[dict | None, str | None]:
    from ..llm.assess import Assessment
    from ..llm.prompts import ASSESS_PROMPT_VERSION

    if profile is None:
        return None, None
    phash = profile_hash(profile, cv_text)
    row = conn.execute(
        """SELECT result_json, error FROM assessments
           WHERE job_id = ? AND profile_hash = ? AND prompt_version = ?
           ORDER BY created_at DESC LIMIT 1""",
        (job_id, phash, ASSESS_PROMPT_VERSION),
    ).fetchone()
    if row is None:
        return None, None
    if row["error"]:
        return None, row["error"]
    try:
        return Assessment.model_validate_json(row["result_json"]).model_dump(), None
    except ValueError:
        return None, "stored assessment could not be parsed"


def create_app() -> FastAPI:
    settings = util.load_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    cli._ensure_data_dir(settings)
    cfg = util.load_cfg(settings)

    def _safe_profile() -> Profile | None:
        """load_profile without crashing the route on a hand-edited invalid profile.yaml."""
        try:
            return util.load_profile(settings)
        except Exception:
            log.warning("profile.yaml is invalid; treating it as missing", exc_info=True)
            return None

    def _scheduled_run() -> None:
        try:
            profile = _safe_profile()
            run_once(settings, util.load_cfg(settings), profile, use_llm=True)
        except (RunInProgress, ProfileMissing) as exc:
            log.warning("scheduled run skipped: %s", exc)
        except Exception:
            log.exception("scheduled run failed")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        scheduler = BackgroundScheduler(timezone=cfg.schedule.timezone)
        scheduler.add_job(
            _scheduled_run,
            CronTrigger.from_crontab(cfg.schedule.cron, timezone=cfg.schedule.timezone),
            id="stellenradar-run",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        conn = get_conn()
        try:
            orphaned = fail_orphaned_runs(conn)
        finally:
            conn.close()
        if orphaned:
            log.warning("marked %d orphaned run(s) as failed", orphaned)
            # A crashed run may have committed postings without ever scoring them:
            # repair them now so they are neither visible unblocked nor unscored.
            # An invalid hand-edited profile.yaml must not crash server startup.
            profile = _safe_profile()
            if profile is not None:
                conn = get_conn()
                try:
                    rescore(conn, profile, util.read_cv_text(settings), cfg)
                    log.warning("re-scored jobs after %d orphaned run(s)", orphaned)
                finally:
                    conn.close()
        scheduler.start()
        app.state.scheduler = scheduler
        try:
            yield
        finally:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="StellenRadar", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    # Batch LLM assessment state; guarded by _batch_lock. One batch at a time.
    _batch_lock = threading.Lock()
    _batch = {"running": False, "total": 0, "done": 0, "ok": 0, "errors": 0, "error": ""}

    def get_conn() -> sqlite3.Connection:
        conn = db.connect(util.db_path(settings))
        db.migrate(conn)
        return conn

    def base_ctx(request: Request, **extra: object) -> dict:
        return {"request": request, "settings": settings, "llm_configured": _llm_configured(settings), **extra}

    def _pending_count(settings: Settings) -> int:
        """Number of jobs eligible for a batch LLM assessment (button label)."""
        if not _llm_configured(settings):
            return 0
        try:
            profile = _safe_profile()
            if profile is None:
                return 0
            from ..llm.assess import max_limit, pending_candidates

            limit = max_limit(None, cfg)
            if limit == 0:  # batch_max_jobs: 0 disables the batch
                return 0
            conn = get_conn()
            try:
                return len(pending_candidates(conn, profile, util.read_cv_text(settings), cfg, limit))
            finally:
                conn.close()
        except Exception:
            log.warning("could not count pending assessments", exc_info=True)
            return 0

    def _index_context(request: Request) -> dict:
        """Shared context for the full jobs page (index.html)."""
        filters = _parse_filters(request)
        conn = get_conn()
        try:
            rows, total_pages = _job_rows(conn, filters)
            all_sources = [
                r["source"] for r in conn.execute("SELECT DISTINCT source FROM postings ORDER BY source").fetchall()
            ]
        finally:
            conn.close()
        has_filters = bool(
            filters["q"]
            or filters["min_score"] is not None
            or filters["source"]
            or filters["status"] != "active"
            or not filters["show_ghost"]
            or filters["show_blocked"]
            or filters["show_hidden"]
        )
        return {
            "rows": rows,
            "total_pages": total_pages,
            "filters": filters,
            "all_sources": all_sources,
            "page": filters["page"],
            "batch_total": _pending_count(settings),
            "has_filters": has_filters,
        }

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        return templates.TemplateResponse(
            request, "index.html", base_ctx(request, **_index_context(request))
        )

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs(request: Request):
        # HTMX filter/pagination requests get the bare table partial.
        # Full-page navigations (reload, bookmark, direct link) get the whole
        # page so the CSS and filter form are present.
        if request.headers.get("HX-Request") == "true":
            filters = _parse_filters(request)
            conn = get_conn()
            try:
                rows, total_pages = _job_rows(conn, filters)
            finally:
                conn.close()
            has_filters = bool(
                filters["q"]
                or filters["min_score"] is not None
                or filters["source"]
                or filters["status"] != "active"
                or not filters["show_ghost"]
                or filters["show_blocked"]
                or filters["show_hidden"]
            )
            return templates.TemplateResponse(
                request,
                "partials/job_table.html",
                base_ctx(
                    request,
                    rows=rows,
                    total_pages=total_pages,
                    filters=filters,
                    page=filters["page"],
                    has_filters=has_filters,
                ),
            )
        return templates.TemplateResponse(
            request, "index.html", base_ctx(request, **_index_context(request))
        )

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_detail(request: Request, job_id: int):
        conn = get_conn()
        try:
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                return templates.TemplateResponse(
                    request, "partials/error.html", base_ctx(request, message="Job not found"), status_code=404
                )
            postings = conn.execute(
                "SELECT * FROM postings WHERE job_id = ? ORDER BY id", (job_id,)
            ).fetchall()
            application = conn.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            profile = _safe_profile()
            cv_text = util.read_cv_text(settings)
            assessment, assessment_error = _assessment_for(conn, job_id, profile, cv_text)
            kununu = conn.execute(
                "SELECT * FROM kununu_companies WHERE company_norm = ?", (job["company_norm"],)
            ).fetchone()
            salary = conn.execute("SELECT * FROM salary_estimates WHERE job_id = ?", (job_id,)).fetchone()
        finally:
            conn.close()
        blocked = []
        try:
            blocked = json.loads(job["blocked_reasons"] or "[]")
        except ValueError:
            pass
        ghost_reasons = []
        try:
            ghost_reasons = json.loads(job["ghost_reasons"] or "[]")
        except ValueError:
            pass
        return templates.TemplateResponse(
            request,
            "job_detail.html",
            base_ctx(
                request,
                job=job,
                postings=postings,
                application=application,
                assessment=assessment,
                assessment_error=assessment_error,
                kununu=kununu,
                salary=salary,
                description_html=render_md(job["description"]),
                blocked_reasons=blocked,
                ghost_reasons_text=", ".join(ghost_reasons),
                stages=STAGES,
            ),
        )

    def _set_stage(conn: sqlite3.Connection, job_id: int, stage: str, now: str) -> None:
        existing = conn.execute("SELECT stage FROM applications WHERE job_id = ?", (job_id,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO applications (job_id, stage, applied_at, updated_at) VALUES (?, ?, ?, ?)",
                (job_id, stage, now if stage == "applied" else None, now),
            )
        else:
            applied_at = None
            # re-saving the same stage (e.g. "applied") must not reset applied_at
            if stage == "applied" and existing["stage"] != "applied":
                applied_at = now
            if applied_at:
                conn.execute(
                    "UPDATE applications SET stage = ?, applied_at = ?, updated_at = ? WHERE job_id = ?",
                    (stage, applied_at, now, job_id),
                )
            else:
                conn.execute(
                    "UPDATE applications SET stage = ?, updated_at = ? WHERE job_id = ?", (stage, now, job_id)
                )
        conn.execute(
            "INSERT INTO application_events (job_id, from_stage, to_stage, at) VALUES (?, ?, ?, ?)",
            (job_id, existing["stage"] if existing else None, stage, now),
        )
        conn.commit()

    @app.post("/jobs/{job_id}/stage", response_class=HTMLResponse)
    def set_stage(request: Request, job_id: int, stage: str = Form(...)):
        if stage not in STAGES:
            return templates.TemplateResponse(
                request, "partials/error.html", base_ctx(request, message="Invalid stage"), status_code=400
            )
        conn = get_conn()
        try:
            if conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone() is None:
                return templates.TemplateResponse(
                    request, "partials/error.html", base_ctx(request, message="Job not found"), status_code=404
                )
            _set_stage(conn, job_id, stage, util.utcnow())
        finally:
            conn.close()
        if request.headers.get("HX-Target") == "board":
            return _render_board(request)
        # re-render the detail page so all panels stay consistent
        return _render_detail(request, job_id)

    def _render_detail(request: Request, job_id: int) -> HTMLResponse:
        # reuse job_detail logic by calling it directly
        return job_detail(request, job_id)  # type: ignore[return-value]

    @app.post("/jobs/{job_id}/hide", response_class=HTMLResponse)
    def toggle_hide(request: Request, job_id: int):
        conn = get_conn()
        try:
            conn.execute("UPDATE jobs SET hidden = 1 - hidden WHERE id = ?", (job_id,))
            conn.commit()
        finally:
            conn.close()
        return _render_detail(request, job_id)

    @app.post("/jobs/{job_id}/assess", response_class=HTMLResponse)
    def assess_job(request: Request, job_id: int):
        if not _llm_configured(settings):
            return templates.TemplateResponse(
                request, "partials/error.html", base_ctx(request, message="LLM not configured (set LLM_BASE_URL, LLM_MODEL)")
            )
        from ..llm.assess import assess_one
        from ..llm.client import LLMClient

        conn = get_conn()
        try:
            profile = _safe_profile()
            if profile is None:
                return templates.TemplateResponse(
                    request, "partials/assess_result.html", base_ctx(request, success=False, score=None, message="no profile")
                )
            job = conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                return templates.TemplateResponse(
                    request, "partials/error.html", base_ctx(request, message="Job not found"), status_code=404
                )
            cv_text = util.read_cv_text(settings)
            client = LLMClient(settings, cfg)
            message = ""
            try:
                ok = assess_one(conn, client, job_id, profile, cv_text, cfg)
            except Exception as exc:
                log.exception("assessment failed for job %s", job_id)
                ok = False
                message = repr(exc)
            rescore(conn, profile, cv_text, cfg)
            conn.commit()
            score = None
            if ok:
                row = conn.execute("SELECT llm_score FROM jobs WHERE id = ?", (job_id,)).fetchone()
                score = row["llm_score"] if row else None
        finally:
            conn.close()
        return templates.TemplateResponse(
            request, "partials/assess_result.html", base_ctx(request, success=ok, score=score, message=message)
        )

    @app.post("/assess-all", response_class=HTMLResponse)
    def assess_all_jobs(request: Request):
        """Start a batch LLM assessment of all unrated candidates in the background."""
        if not _llm_configured(settings):
            return templates.TemplateResponse(
                request, "partials/error.html", base_ctx(request, message="LLM not configured (set LLM_BASE_URL, LLM_MODEL)")
            )
        from ..llm.assess import max_limit, pending_candidates
        from ..llm.client import LLMClient

        conn = get_conn()
        try:
            profile = _safe_profile()
            if profile is None:
                return templates.TemplateResponse(
                    request, "partials/batch_assess_started.html", base_ctx(request, started=False, message="no profile")
                )
            cv_text = util.read_cv_text(settings)
            limit = max_limit(None, cfg)
            if limit == 0:  # batch_max_jobs: 0 disables the batch
                return templates.TemplateResponse(
                    request, "partials/batch_assess_started.html", base_ctx(request, started=False, message="batch assessment disabled (llm.batch_max_jobs: 0)")
                )
            total = len(pending_candidates(conn, profile, cv_text, cfg, limit))
            client = LLMClient(settings, cfg)
        finally:
            conn.close()

        with _batch_lock:
            if _batch["running"]:
                return templates.TemplateResponse(
                    request, "partials/batch_assess_started.html", base_ctx(request, started=False, message="a batch is already running")
                )
            _batch.update({"running": True, "total": total, "done": 0, "ok": 0, "errors": 0, "error": ""})

        def _worker() -> None:
            from ..llm.assess import assess_all

            conn = None
            try:
                conn = get_conn()

                def _on_done(job_id: int, ok: bool) -> None:
                    with _batch_lock:
                        _batch["done"] += 1
                        _batch["ok" if ok else "errors"] += 1

                assess_all(conn, client, profile, cv_text, cfg, limit=limit, on_done=_on_done)
            except Exception as exc:
                log.exception("batch assess failed")
                with _batch_lock:
                    _batch["error"] = repr(exc)
            finally:
                if conn is not None:
                    conn.close()
                with _batch_lock:
                    _batch["running"] = False

        threading.Thread(target=_worker, daemon=True).start()
        return templates.TemplateResponse(request, "partials/batch_assess_started.html", base_ctx(request, started=True, total=total, message=""))

    @app.get("/assess-all/progress", response_class=HTMLResponse)
    def assess_all_progress(request: Request):
        """Pollable progress bar for the batch assessment."""
        with _batch_lock:
            running = _batch["running"]
            total = _batch["total"]
            done = _batch["done"]
            ok = _batch["ok"]
            errors = _batch["errors"]
            error = _batch["error"]
        # a concurrent run can add candidates after `total` was computed: clamp the display
        pct = int(100 * min(done, total) / total) if total else (100 if not running else 0)
        return templates.TemplateResponse(
            request,
            "partials/batch_assess_progress.html",
            base_ctx(request, running=running, total=total, done=done, ok=ok, errors=errors, error=error, pct=pct),
        )

    @app.post("/jobs/{job_id}/notes", response_class=HTMLResponse)
    def save_notes(request: Request, job_id: int, notes: str = Form(...)):
        conn = get_conn()
        try:
            if conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone() is None:
                return templates.TemplateResponse(
                    request, "partials/error.html", base_ctx(request, message="Job not found"), status_code=404
                )
            now = util.utcnow()
            existing = conn.execute("SELECT job_id FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO applications (job_id, stage, notes, updated_at) VALUES (?, 'interested', ?, ?)",
                    (job_id, notes, now),
                )
                conn.execute(
                    "INSERT INTO application_events (job_id, from_stage, to_stage, at) VALUES (?, NULL, 'interested', ?)",
                    (job_id, now),
                )
            else:
                conn.execute("UPDATE applications SET notes = ?, updated_at = ? WHERE job_id = ?", (notes, now, job_id))
            conn.commit()
        finally:
            conn.close()
        return _render_detail(request, job_id)

    @app.post("/jobs/{job_id}/cover-letter", response_class=HTMLResponse)
    def cover_letter(request: Request, job_id: int):
        if not _llm_configured(settings):
            return templates.TemplateResponse(
                request, "partials/error.html", base_ctx(request, message="LLM not configured (set LLM_BASE_URL, LLM_MODEL)")
            )
        from ..llm.assess import Assessment
        from ..llm.client import LLMClient
        from ..llm.cover_letter import generate, persist_cover_letter

        conn = get_conn()
        try:
            job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                return templates.TemplateResponse(
                    request, "partials/error.html", base_ctx(request, message="Job not found"), status_code=404
                )
            profile = _safe_profile()
            if profile is None:
                return templates.TemplateResponse(
                    request, "partials/error.html", base_ctx(request, message="profile.yaml missing")
                )
            cv_text = util.read_cv_text(settings)
            assessment_data, _err = _assessment_for(conn, job_id, profile, cv_text)
            assessment = Assessment.model_validate(assessment_data) if assessment_data else None
            client = LLMClient(settings, cfg)
            try:
                letter = generate(job, assessment, profile, cv_text, client)
            except Exception as exc:  # surface LLM failures in the UI instead of a 500
                log.exception("cover letter generation failed for job %s", job_id)
                return templates.TemplateResponse(
                    request,
                    "partials/error.html",
                    base_ctx(request, message=f"cover letter failed: {exc!r}"),
                )
            existing = conn.execute("SELECT cover_letter FROM applications WHERE job_id = ?", (job_id,)).fetchone()
            if existing is not None and existing["cover_letter"]:
                notice = "Not saved: click “Save letter” to replace your saved letter."
            else:
                persist_cover_letter(conn, job_id, letter)
                conn.commit()
                notice = ""
        finally:
            conn.close()
        return templates.TemplateResponse(
            request, "partials/cover_letter.html", base_ctx(request, job_id=job_id, letter=letter, notice=notice)
        )

    @app.post("/jobs/{job_id}/cover-letter/save", response_class=HTMLResponse)
    def save_cover_letter(request: Request, job_id: int, cover_letter: str = Form(...)):
        from ..llm.cover_letter import persist_cover_letter

        conn = get_conn()
        try:
            if conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone() is None:
                return templates.TemplateResponse(
                    request, "partials/error.html", base_ctx(request, message="Job not found"), status_code=404
                )
            persist_cover_letter(conn, job_id, cover_letter)
            conn.commit()
        finally:
            conn.close()
        return templates.TemplateResponse(request, "partials/saved.html", base_ctx(request))

    @app.get("/board", response_class=HTMLResponse)
    def board(request: Request):
        return _render_board(request)

    def _render_board(request: Request) -> HTMLResponse:
        conn = get_conn()
        try:
            rows = conn.execute(
                """SELECT j.id, j.title, j.company, j.city, j.final_score, j.llm_score, j.ghost_score,
                          (length(j.description) < ?) AS no_desc,
                          (SELECT group_concat(DISTINCT p.source) FROM postings p WHERE p.job_id = j.id) AS sources,
                          a.stage, a.applied_at, a.updated_at
                   FROM applications a JOIN jobs j ON j.id = a.job_id
                   ORDER BY a.updated_at DESC""",
                (MIN_DESCRIPTION_CHARS,),
            ).fetchall()
        finally:
            conn.close()
        columns: dict[str, list[dict]] = {stage: [] for stage in STAGES}
        for row in rows:
            card = dict(row)
            card["sources"] = row["sources"].split(",") if row["sources"] else []
            card["date"] = (row["applied_at"] or row["updated_at"])[:10]
            columns.setdefault(row["stage"], []).append(card)
        return templates.TemplateResponse(request, "board.html", base_ctx(request, columns=columns, stages=STAGES))

    @app.get("/runs", response_class=HTMLResponse)
    def runs_page(request: Request):
        conn = get_conn()
        try:
            rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 50").fetchall()
            run_active = any(r["status"] == "running" for r in rows)
        finally:
            conn.close()
        runs = []
        for row in rows:
            stats = {}
            errors = {}
            try:
                stats = json.loads(row["stats_json"] or "{}")
                errors = json.loads(row["errors_json"] or "{}")
            except ValueError:
                pass
            duration = None
            if row["finished_at"] and row["started_at"]:
                try:
                    t0 = datetime.fromisoformat(row["started_at"])
                    t1 = datetime.fromisoformat(row["finished_at"])
                    duration = round((t1 - t0).total_seconds(), 1)
                except ValueError:
                    pass
            runs.append(
                {
                    **dict(row),
                    "stats_text": ", ".join(f"{k}={v}" for k, v in stats.items() if k != "per_source"),
                    "errors_text": "; ".join(f"{k}: {v}" for k, v in errors.items()),
                    "warnings_text": "; ".join(
                        f"{name}: {w}"
                        for name, entry in (stats.get("per_source") or {}).items()
                        for w in entry.get("warnings", [])
                    ),
                    "duration_s": duration,
                }
            )
        # HTMX polling requests get the bare table partial; full navigations get the page.
        if request.headers.get("HX-Request") == "true":
            return templates.TemplateResponse(
                request,
                "partials/runs_table.html",
                base_ctx(request, runs=runs, run_active=run_active),
            )
        return templates.TemplateResponse(
            request,
            "runs.html",
            base_ctx(
                request,
                runs=runs,
                run_active=run_active,
                stages=progress.STAGES,
                kununu_token=kununu.load_token(settings.data_dir),
                message="",
            ),
        )

    @app.get("/kununu/prompt", response_class=HTMLResponse)
    def kununu_prompt(request: Request):
        """Notice while a manual run waits for a kununu token; empty otherwise."""
        pending = kununu.PROMPT.pending()
        if pending is None or request.headers.get("HX-Request") != "true":
            return HTMLResponse("")
        reason, seconds_left = pending
        return templates.TemplateResponse(
            request,
            "partials/kununu_prompt.html",
            base_ctx(request, reason=reason, seconds_left=seconds_left),
        )

    @app.post("/kununu/token", response_class=HTMLResponse)
    def kununu_save_token(request: Request, token: str = Form("")):
        parsed = kununu.parse_token(token)
        if parsed is None:
            message = "No aws-waf-token found. Paste the cookie value or the whole Cookie header."
        else:
            try:
                accepted = kununu.check_token(parsed)
            except kununu.KununuFetchError as exc:
                message = f"Could not reach kununu: {exc}. Token not saved."
            else:
                if not accepted:
                    message = (
                        "kununu still challenges this token. Reload kununu.com in your browser "
                        "and copy a fresh aws-waf-token."
                    )
                else:
                    kununu.save_token(settings.data_dir, parsed)
                    released = kununu.PROMPT.answer(parsed)
                    message = (
                        "Token saved and verified; the waiting run continues."
                        if released
                        else "Token saved and verified."
                    )
        if request.headers.get("HX-Request") == "true":
            return templates.TemplateResponse(
                request,
                "partials/kununu_token.html",
                base_ctx(request, kununu_token=kununu.load_token(settings.data_dir), message=message),
            )
        return RedirectResponse("/runs", status_code=303)

    @app.post("/kununu/skip", response_class=HTMLResponse)
    def kununu_skip(request: Request):
        kununu.PROMPT.answer(None)
        if request.headers.get("HX-Request") == "true":
            return HTMLResponse("")
        return RedirectResponse("/runs", status_code=303)

    @app.get("/runs/progress", response_class=HTMLResponse)
    def runs_progress(request: Request):
        """Live phase progress of the active run; empty while no run is active."""
        run = progress.active()
        if run is None:
            return HTMLResponse("")
        started = util.parse_iso(run.started_at)
        elapsed_s = int((datetime.now(UTC) - started).total_seconds()) if started else 0
        ctx = base_ctx(request, run=run, steps=run.view(), elapsed_s=elapsed_s)
        if request.headers.get("HX-Request") == "true":
            return templates.TemplateResponse(request, "partials/run_progress.html", ctx)
        return HTMLResponse("")

    @app.post("/runs", response_class=HTMLResponse)
    def trigger_run(request: Request, stages: list[str] | None = Form(None)):  # noqa: B008
        # No `stages` field (API/legacy clients) runs everything; the form always sends a
        # hidden empty sentinel so "every box unticked" is distinguishable from "absent".
        selected: set[str] | None = None
        if stages is not None:
            selected = {s for s in stages if s in progress.STAGES}
            if not selected:
                return templates.TemplateResponse(
                    request, "partials/error.html", base_ctx(request, message="Select at least one job to run.")
                )
            if selected == set(progress.STAGES):
                selected = None
        # Claim the run here, in the request thread: a concurrent run (scheduler or
        # another trigger) is reported to the user instead of dying in the background.
        conn = get_conn()
        try:
            run_id = claim_run(conn)
        except RunInProgress:
            return templates.TemplateResponse(request, "partials/run_in_progress.html", base_ctx(request))
        finally:
            conn.close()

        def _bg_run() -> None:
            try:
                profile = util.load_profile(settings)
                cfg_now = util.load_cfg(settings)
            except Exception as exc:
                log.exception("manual run could not start")
                conn2 = get_conn()
                try:
                    fail_run(conn2, run_id, {"fatal": repr(exc)})
                finally:
                    conn2.close()
                return
            try:
                wait_s = cfg_now.kununu.token_wait_s
                run_once(
                    settings,
                    cfg_now,
                    profile,
                    stages=selected,
                    use_llm=True,
                    run_id=run_id,
                    ask_kununu_token=(lambda reason: kununu.PROMPT.ask(reason, wait_s)) if wait_s > 0 else None,
                )
            except ProfileMissing:
                log.info("manual run skipped: profile missing")
            except Exception:
                log.exception("manual run failed")

        thread = threading.Thread(target=_bg_run, daemon=True)
        thread.start()
        return templates.TemplateResponse(request, "partials/run_started.html", base_ctx(request))

    @app.get("/profile", response_class=HTMLResponse)
    def profile_page(request: Request, message: str = ""):
        profile_path = settings.data_dir / "profile.yaml"
        profile_text = profile_path.read_text(encoding="utf-8") if profile_path.exists() else ""
        return templates.TemplateResponse(
            request,
            "profile.html",
            base_ctx(request, profile_text=profile_text, message=message),
        )

    @app.post("/profile", response_class=HTMLResponse)
    def save_profile(request: Request, profile_yaml: str = Form(...)):
        try:
            raw = yaml.safe_load(profile_yaml) or {}
            if not isinstance(raw, dict):
                raise TypeError("profile.yaml must contain a YAML mapping")
            Profile.model_validate(raw)
        except Exception as exc:  # noqa: BLE001

            return templates.TemplateResponse(
                request,
                "profile.html",
                base_ctx(request, profile_text=profile_yaml, message=f"Invalid profile: {exc}"),
            )
        profile_path = settings.data_dir / "profile.yaml"
        tmp_path = profile_path.with_name("profile.yaml.tmp")
        try:
            tmp_path.write_text(profile_yaml, encoding="utf-8")
            os.replace(tmp_path, profile_path)
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            return templates.TemplateResponse(
                request,
                "profile.html",
                base_ctx(request, profile_text=profile_yaml, message=f"Could not save: {exc}"),
            )
        return templates.TemplateResponse(
            request, "profile.html", base_ctx(request, profile_text=profile_yaml, message="Saved.")
        )

    @app.post("/profile/cv", response_class=HTMLResponse)
    def upload_cv(
        request: Request,
        cv: UploadFile,
        wo: str = Form(""),
        umkreis_km: int = Form(50),
    ):
        wo = wo.strip()
        form_ctx = {"last_wo": wo, "last_umkreis_km": umkreis_km}
        if not 1 <= umkreis_km <= MAX_RADIUS_KM:
            return templates.TemplateResponse(
                request,
                "profile.html",
                base_ctx(
                    request, profile_text="", message=f"Radius must be 1-{MAX_RADIUS_KM} km", **form_ctx
                ),
            )
        if not _llm_configured(settings):
            return templates.TemplateResponse(
                request,
                "profile.html",
                base_ctx(request, profile_text="", message="LLM not configured (set LLM_BASE_URL, LLM_MODEL)", **form_ctx),
            )
        from ..llm.client import LLMClient
        from ..llm.profile_from_cv import draft_profile, extract_cv_text

        suffix = Path(cv.filename or "cv.bin").suffix.lower()
        if suffix not in (".pdf", ".md", ".txt"):
            return templates.TemplateResponse(
                request, "profile.html", base_ctx(request, profile_text="", message="unsupported CV format", **form_ctx)
            )
        # stream-read with the cap enforced: a huge upload must not be buffered fully
        payload = bytearray()
        while chunk := cv.file.read(1024 * 1024):
            payload.extend(chunk)
            if len(payload) > MAX_CV_BYTES:
                return templates.TemplateResponse(
                    request, "profile.html", base_ctx(request, profile_text="", message="CV too large (max 10 MB)", **form_ctx)
                )
        # write to a temp name: a .md upload must never touch the live cv.md before
        # the draft succeeded (the old code overwrote it, then deleted it on failure)
        dest = settings.data_dir / f"cv_upload{suffix}"
        dest.write_bytes(bytes(payload))
        try:
            cv_text = extract_cv_text(dest)
            client = LLMClient(settings, cfg)
            profile = draft_profile(client, cv_text, search_wo=wo or None, search_umkreis_km=umkreis_km)
            # only overwrite the extracted CV once the draft actually succeeded
            (settings.data_dir / "cv.md").write_text(cv_text, encoding="utf-8")
            draft_yaml = yaml.safe_dump(
                {k: v for k, v in profile.model_dump(mode="json").items() if k not in ("name",)},
                sort_keys=False,
                allow_unicode=True,
            )
        except Exception as exc:
            log.exception("profile draft failed")
            # do not leave a stale uploaded CV behind when the draft failed
            dest.unlink(missing_ok=True)
            return templates.TemplateResponse(
                request, "profile.html", base_ctx(request, profile_text="", message=f"draft failed: {exc!r}", **form_ctx)
            )
        # success: promote the uploaded file to cv{suffix} (replaces the old upload)
        final = settings.data_dir / f"cv{suffix}"
        dest.replace(final)
        return templates.TemplateResponse(
            request, "profile.html", base_ctx(request, profile_text="", message="", draft_text=draft_yaml, **form_ctx)
        )

    return app