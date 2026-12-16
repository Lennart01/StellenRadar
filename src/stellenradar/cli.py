"""StellenRadar CLI (typer)."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import typer
import yaml

from . import db, progress, util
from .config import DEFAULTS_DIR
from .profile import MAX_RADIUS_KM

app = typer.Typer(help="StellenRadar: self-hosted job tracker for Germany.", no_args_is_help=True)
profile_app = typer.Typer(help="Profile management.", no_args_is_help=True)
app.add_typer(profile_app, name="profile")


def _ensure_data_dir(settings) -> Path:
    """Create the data dir and copy default config/profile when missing."""
    data_dir: Path = settings.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    for name in ("config.yaml", "profile.yaml"):
        target = data_dir / name
        if not target.exists():
            shutil.copyfile(DEFAULTS_DIR / name, target)
        elif name == "profile.yaml" and _is_old_bundled_profile(target.read_text(encoding="utf-8")):
            # A profile copied by an older version still carries the old bundled
            # Berlin search term; the packaged default is neutral, so refresh it.
            # A user-edited profile is never touched.
            shutil.copyfile(DEFAULTS_DIR / name, target)
    conn = db.connect(util.db_path(settings))
    db.migrate(conn)
    conn.close()
    return data_dir


_OLD_BUNDLED_PROFILE = {
    "name": "",
    "cv_path": "cv.md",
    "target_titles": [],
    "seniority": ["mid", "senior"],
    "must_have": [],
    "nice_to_have": [],
    "exclude_title_keywords": [],
    "exclude_companies": [],
    "block_zeitarbeit": True,
    "min_salary_eur": None,
    "remote": "any",
    "languages": {"german": "C1", "english": "C1"},
    "locations": [{"wo": "Berlin", "umkreis_km": 50}],
}


def _is_old_bundled_profile(text: str) -> bool:
    """True when a profile.yaml is still the old bundled default (untouched Berlin placeholder).

    Compared as parsed YAML, so comment-only edits of the old default do not block
    the refresh; any user content (titles, keywords, locations) keeps the file as-is.
    """
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError:
        return False
    return isinstance(raw, dict) and raw == _OLD_BUNDLED_PROFILE


@app.command()
def init() -> None:
    """Create the data dir, default config/profile, and the database."""
    settings = util.load_settings()
    data_dir = _ensure_data_dir(settings)
    typer.echo(f"data dir: {data_dir}")
    typer.echo("wrote config.yaml / profile.yaml (if missing) and ran migrations")


@profile_app.command("init")
def profile_init(
    cv: Path = typer.Option(..., "--cv", help="CV file (.pdf, .md or .txt) to extract the profile from."),  # noqa: B008
    force: bool = typer.Option(False, "--force", help="Overwrite an existing profile.yaml."),
    wo: str = typer.Option("", "--wo", help="Search city for the generated locations (a CV carries none)."),
    umkreis_km: int = typer.Option(50, "--umkreis-km", min=1, max=MAX_RADIUS_KM, help="Search radius in km."),
) -> None:
    """Draft profile.yaml from a CV via the LLM endpoint."""
    settings = util.load_settings()
    _ensure_data_dir(settings)
    if not settings.LLM_BASE_URL or not settings.LLM_MODEL:
        raise typer.BadParameter("LLM_BASE_URL and LLM_MODEL must be set (see .env)")
    profile_path = settings.data_dir / "profile.yaml"
    if profile_path.exists() and not force:
        # _ensure_data_dir copies the packaged default; an untouched copy must not
        # block the documented fresh-install flow. A user-edited profile still does.
        untouched = profile_path.read_bytes() == (DEFAULTS_DIR / "profile.yaml").read_bytes()
        if not untouched:
            typer.echo(f"{profile_path} already exists; pass --force to overwrite", err=True)
            raise typer.Exit(code=1)

    from .llm.client import LLMClient
    from .llm.profile_from_cv import draft_profile, extract_cv_text

    try:
        cv_text = extract_cv_text(cv)
    except Exception as exc:  # pypdf raises PdfReadError, not ValueError/OSError
        raise typer.BadParameter(f"cannot read CV {cv}: {exc}") from exc
    cfg = util.load_cfg(settings)
    client = LLMClient(settings, cfg)
    profile = draft_profile(client, cv_text, search_wo=wo.strip() or None, search_umkreis_km=umkreis_km)
    cv_dest = settings.data_dir / "cv.md"
    cv_dest.write_text(cv_text, encoding="utf-8")
    data = profile.model_dump(mode="json")
    data.pop("name", None)
    data["cv_path"] = "cv.md"
    import yaml

    profile_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    typer.echo(f"wrote {profile_path} and {cv_dest}")
    if not profile.locations:
        typer.echo(
            "warning: no locations set, so no job queries will run; "
            "pass --wo CITY or add `locations` to profile.yaml",
            err=True,
        )


@app.command("test-llm")
def test_llm() -> None:
    """Check the configured OpenAI-compatible endpoint with a trivial call."""
    import time

    from pydantic import BaseModel

    from .llm.client import LLMClient

    settings = util.load_settings()
    cfg = util.load_cfg(settings)
    if not settings.LLM_BASE_URL or not settings.LLM_MODEL:
        typer.echo("LLM_BASE_URL and LLM_MODEL must be set (see .env)", err=True)
        raise typer.Exit(code=1)

    class Ok(BaseModel):
        ok: bool
        model: str

    client = LLMClient(settings, cfg)
    t0 = time.monotonic()
    try:
        result = client.chat_json(
            [{"role": "user", "content": 'Reply with ok=true and model set to the model name you are running as.'}],
            Ok,
        )
    except Exception as exc:
        typer.echo(f"FAILED: {exc!r}", err=True)
        raise typer.Exit(code=1) from exc
    latency = time.monotonic() - t0
    typer.echo(f"ok={result.ok} model={result.model} latency={latency:.2f}s")
    if not result.ok:
        raise typer.Exit(code=1)


@app.command("notify-test")
def notify_test() -> None:
    """Post one test embed to the configured Discord webhook."""
    from .notify.discord import notify_test as _notify_test

    settings = util.load_settings()
    if not settings.DISCORD_WEBHOOK_URL:
        typer.echo("DISCORD_WEBHOOK_URL is not set (see .env)", err=True)
        raise typer.Exit(code=1)
    ok = _notify_test(settings.DISCORD_WEBHOOK_URL)
    if not ok:
        raise typer.Exit(code=1)


def _tty_token_prompt(data_dir: Path, timeout_s: int) -> Callable[[str], str | None]:
    """Prompt on the terminal for a kununu token; reads lines until one holds a token."""
    import select
    import time

    from . import kununu

    def ask(reason: str) -> str | None:
        typer.echo(
            f"kununu: {reason}. Paste the aws-waf-token cookie value or the whole Cookie header "
            f"(empty line skips, {timeout_s}s timeout):",
            err=True,
        )
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([sys.stdin], [], [], remaining)
            if not ready:
                return None
            line = sys.stdin.readline()
            if not line.strip():
                return None
            token = kununu.parse_token(line)
            if token is not None:
                kununu.save_token(data_dir, token)
                return token

    return ask


@app.command()
def run(
    source: list[str] | None = typer.Option(None, "--source", help="Restrict to these sources."),  # noqa: B008
    stage: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--stage",
        help="Run only these stages (repeatable): " + ", ".join(progress.STAGES) + ". Default: all.",  # noqa: B008
    ),
    no_llm: bool = typer.Option(False, "--no-llm", help="Skip LLM assessment."),
) -> None:
    """Fetch from all sources, dedup, score, notify (or only the given --stage s)."""
    from .pipeline import ProfileMissing, RunInProgress, run_once

    bad = set(stage or ()) - set(progress.STAGES)
    if bad:
        raise typer.BadParameter(
            f"unknown stage(s): {', '.join(sorted(bad))}; choose from {', '.join(progress.STAGES)}"
        )
    util.setup_logging()
    settings = util.load_settings()
    _ensure_data_dir(settings)
    cfg = util.load_cfg(settings)
    profile = util.load_profile(settings)
    if profile is None:
        typer.echo("profile.yaml missing: run `stellenradar init` first", err=True)
        raise typer.Exit(code=1)
    try:
        ask = (
            _tty_token_prompt(settings.data_dir, cfg.kununu.token_wait_s)
            if sys.stdin.isatty() and cfg.kununu.token_wait_s > 0
            else None
        )
        run_id = run_once(
            settings,
            cfg,
            profile,
            only_sources=set(source) if source else None,
            stages=set(stage) if stage else None,
            use_llm=not no_llm,
            ask_kununu_token=ask,
        )
    except (RunInProgress, ProfileMissing) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    conn = util.get_conn(settings)
    row = conn.execute("SELECT stats_json, errors_json, status FROM runs WHERE id = ?", (run_id,)).fetchone()
    conn.close()
    import json

    stats = json.loads(row["stats_json"])
    errors = json.loads(row["errors_json"])
    typer.echo(f"run #{run_id} status={row['status']}")
    for key in ("new", "attached", "repost", "repost_events", "seen", "blocked", "assessed", "notified"):
        typer.echo(f"  {key}: {stats.get(key, 0)}")
    per_source = stats.get("per_source", {})
    for name, counts in per_source.items():
        typer.echo(f"  [{name}] {counts}")
    for name, err in errors.items():
        typer.echo(f"  ERROR [{name}]: {err}", err=True)
    if row["status"] != "ok":
        raise typer.Exit(code=1)


@app.command()
def rescore(
    llm: bool = typer.Option(False, "--llm", help="Also run LLM assessments for unrated jobs."),
) -> None:
    """Re-run matching (blockers, BM25, final score) over all active jobs."""
    util.setup_logging()
    settings = util.load_settings()
    cfg = util.load_cfg(settings)
    profile = util.load_profile(settings)
    if profile is None:
        typer.echo("profile.yaml missing: run `stellenradar init` first", err=True)
        raise typer.Exit(code=1)
    from .matching.score import rescore

    conn = util.get_conn(settings)
    cv_text = util.read_cv_text(settings)
    rescore(conn, profile, cv_text, cfg)
    assessed = 0
    if llm:
        from .llm.assess import assess_pending
        from .llm.client import LLMClient

        client = LLMClient(settings, cfg)
        assessed = assess_pending(conn, client, profile, cv_text, cfg)
    conn.close()
    typer.echo(f"rescore done; assessed {assessed} job(s)")


@app.command("assess-all")
def assess_all_cmd(
    limit: int | None = typer.Option(None, "--limit", min=1, help="Cap the number of jobs (default: all)."),
) -> None:
    """Batch LLM-assess every unrated job, with a progress bar."""
    util.setup_logging()
    settings = util.load_settings()
    cfg = util.load_cfg(settings)
    if not settings.LLM_BASE_URL or not settings.LLM_MODEL:
        typer.echo("LLM_BASE_URL and LLM_MODEL must be set (see .env)", err=True)
        raise typer.Exit(code=1)
    profile = util.load_profile(settings)
    if profile is None:
        typer.echo("profile.yaml missing: run `stellenradar init` first", err=True)
        raise typer.Exit(code=1)

    from .llm.assess import assess_all, max_limit, pending_candidates
    from .llm.client import LLMClient

    conn = util.get_conn(settings)
    cv_text = util.read_cv_text(settings)
    effective = max_limit(limit, cfg)
    if effective == 0:  # llm.batch_max_jobs: 0 disables the batch
        typer.echo("batch assessment disabled (llm.batch_max_jobs: 0)")
        conn.close()
        return
    candidates = pending_candidates(conn, profile, cv_text, cfg, effective)
    total = len(candidates)
    if total == 0:
        typer.echo("nothing to assess: no unrated candidate jobs")
        conn.close()
        return

    client = LLMClient(settings, cfg)
    done = 0

    def _on_done(job_id: int, ok: bool) -> None:
        nonlocal done
        done += 1
        status = "ok" if ok else "failed"
        typer.echo(f"[{done}/{total}] job {job_id}: {status}", err=True)

    ok = assess_all(conn, client, profile, cv_text, cfg, limit=effective, on_done=_on_done)
    conn.close()
    typer.echo(f"assessed {ok}/{total} job(s)")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
) -> None:
    """Run the web UI and built-in scheduler."""
    util.setup_logging()
    import uvicorn

    from .web.app import create_app

    uvicorn.run(create_app(), host=host, port=port)


if __name__ == "__main__":
    app()