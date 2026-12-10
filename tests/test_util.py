"""Tests for util.read_cv_text path handling."""

from __future__ import annotations

from pathlib import Path

from stellenradar.config import Settings
from stellenradar.util import read_cv_text


def _settings(tmp_path: Path) -> Settings:
    return Settings(STELLENRADAR_DATA_DIR=tmp_path, _env_file=None)


def test_read_cv_text_reads_profile_cv_path(tmp_path: Path) -> None:
    (tmp_path / "cv.md").write_text("hello cv", encoding="utf-8")
    (tmp_path / "profile.yaml").write_text("cv_path: cv.md\n", encoding="utf-8")
    assert read_cv_text(_settings(tmp_path)) == "hello cv"


def test_read_cv_text_missing_cv_returns_empty(tmp_path: Path) -> None:
    assert read_cv_text(_settings(tmp_path)) == ""


def test_read_cv_text_rejects_path_escape(tmp_path: Path) -> None:
    secret = tmp_path.parent / "secret.md"
    secret.write_text("secret", encoding="utf-8")
    (tmp_path / "profile.yaml").write_text("cv_path: ../secret.md\n", encoding="utf-8")
    assert read_cv_text(_settings(tmp_path)) == ""
    secret.unlink()


def test_read_cv_text_rejects_absolute_path(tmp_path: Path) -> None:
    (tmp_path / "profile.yaml").write_text("cv_path: /etc/hosts\n", encoding="utf-8")
    assert read_cv_text(_settings(tmp_path)) == ""