from pathlib import Path

from typer.testing import CliRunner

from stellenradar import cli, pipeline, util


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
