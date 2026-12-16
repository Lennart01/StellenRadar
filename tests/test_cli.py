from pathlib import Path

from typer.testing import CliRunner

from stellenradar import cli, pipeline, util
from stellenradar.config import DEFAULTS_DIR, Settings


def test_run_exits_nonzero_unless_the_run_is_ok(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")

    def fake_run_once(settings, cfg, profile, **_kwargs) -> int:
        conn = util.get_conn(settings)
        try:
            cur = conn.execute(
                "INSERT INTO runs (started_at, finished_at, status, errors_json) VALUES ('t', 't', 'partial', ?)",
                ('{"xing": "boom"}',),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    monkeypatch.setattr(pipeline, "run_once", fake_run_once)
    result = CliRunner().invoke(cli.app, ["run", "--no-llm"])
    assert result.exit_code == 1
    assert "status=partial" in result.output


_OLD_BUNDLED = """\
# StellenRadar applicant profile (loaded from <data_dir>/profile.yaml by config.py).
# Generate with: stellenradar profile init --cv path/to/cv.pdf [--force]
name: ""
cv_path: cv.md                 # relative to data dir; plain text/markdown extracted CV
target_titles: []              # e.g. ["Python Entwickler", "Backend Engineer"]
seniority: [mid, senior]       # subset of student|junior|mid|senior|lead
must_have: []                  # each item: string or list of alternatives; ALL items required, alternatives OR'd
nice_to_have: []
exclude_title_keywords: []
exclude_companies: []
block_zeitarbeit: true
min_salary_eur: null           # yearly; blocks only when the salary is known
remote: any                    # any | remote_only
languages: {german: C1, english: C1}   # A1..C2 | native
locations:                      # each location is combined with every target_title (BA) or the first `max_title_queries` titles (scrapers)
  - {wo: Berlin, umkreis_km: 50}"""


def test_ensure_data_dir_refreshes_the_old_bundled_profile(tmp_path: Path):
    settings = Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None)
    (tmp_path / "profile.yaml").write_text(_OLD_BUNDLED, encoding="utf-8")
    cli._ensure_data_dir(settings)
    refreshed = (tmp_path / "profile.yaml").read_text(encoding="utf-8")
    assert refreshed == (DEFAULTS_DIR / "profile.yaml").read_text(encoding="utf-8")


def test_ensure_data_dir_keeps_a_user_edited_profile(tmp_path: Path):
    settings = Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None)
    edited = "target_titles: [Redakteur]\nlocations: [{wo: Berlin, umkreis_km: 50}]\n"
    (tmp_path / "profile.yaml").write_text(edited, encoding="utf-8")
    cli._ensure_data_dir(settings)
    assert (tmp_path / "profile.yaml").read_text(encoding="utf-8") == edited


def test_run_stage_option(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("STELLENRADAR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "")
    captured: dict = {}

    def fake_run_once(settings, cfg, profile, **kwargs) -> int:
        captured.update(kwargs)
        conn = util.get_conn(settings)
        try:
            cur = conn.execute(
                "INSERT INTO runs (started_at, finished_at, status, stats_json, errors_json) "
                "VALUES ('t', 't', 'ok', '{}', '{}')"
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    monkeypatch.setattr(pipeline, "run_once", fake_run_once)
    result = CliRunner().invoke(cli.app, ["run", "--no-llm", "--stage", "kununu", "--stage", "salary"])
    assert result.exit_code == 0, result.output
    assert captured["stages"] == {"kununu", "salary"}

    result = CliRunner().invoke(cli.app, ["run", "--stage", "bogus"])
    assert result.exit_code == 2
