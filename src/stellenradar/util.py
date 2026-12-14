"""Shared helpers used across the pipeline."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from . import config as config_mod
from . import db
from . import profile as profile_mod
from .config import AppConfig, Settings

log = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover
    from .profile import Profile


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s)")


def db_path(settings: Settings) -> Path:
    return settings.data_dir / "stellenradar.db"


def load_settings() -> Settings:
    return Settings()


def load_cfg(settings: Settings) -> AppConfig:
    return config_mod.load_config(settings.data_dir)


def load_profile(settings: Settings) -> Profile | None:
    return profile_mod.load_profile(settings.data_dir)


def read_cv_text(settings: Settings) -> str:
    profile_path = settings.data_dir / "profile.yaml"
    cv_rel = "cv.md"
    if profile_path.exists():
        try:
            raw = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            log.warning("could not read cv_path from %s: %r", profile_path, exc)
            raw = {}
        if not isinstance(raw, dict):
            log.warning("%s is not a YAML mapping; using the default cv_path", profile_path)
            raw = {}
        cv_path_value = raw.get("cv_path")
        if isinstance(cv_path_value, str) and cv_path_value:
            cv_rel = cv_path_value
    # cv_path comes from user-edited YAML; keep it inside the data dir
    # (an absolute path or ../ would otherwise escape it).
    cv_path = (settings.data_dir / cv_rel).resolve()
    data_root = settings.data_dir.resolve()
    if not cv_path.is_relative_to(data_root):
        log.warning("cv_path %r escapes the data dir; ignoring", cv_rel)
        return ""
    if cv_path.exists():
        try:
            return cv_path.read_text(encoding="utf-8", errors="replace")
        except (OSError, UnicodeDecodeError) as exc:
            # a directory, permission problem or broken encoding must not kill a run
            log.warning("could not read cv_path %r: %r", cv_path, exc)
            return ""
    return ""


def get_conn(settings: Settings) -> sqlite3.Connection:
    conn = db.connect(db_path(settings))
    db.migrate(conn)
    return conn


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def dumps_json(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False)