"""Settings and YAML-backed app config."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULTS_DIR = Path(__file__).parent / "defaults"


class Settings(BaseSettings):
    """Environment-backed settings (.env supported)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    LLM_BASE_URL: str | None = None
    LLM_API_KEY: str = "none"
    LLM_MODEL: str | None = None
    DISCORD_WEBHOOK_URL: str | None = None
    # FlareSolverr fallback for Xing when Cloudflare challenges direct requests (docker compose sets http://flaresolverr:8191).
    FLARESOLVERR_URL: str = "http://localhost:8191"
    STELLENRADAR_DATA_DIR: Path = Path("data")

    @property
    def data_dir(self) -> Path:
        return self.STELLENRADAR_DATA_DIR


class StrictModel(BaseModel):
    """Unknown keys are an error: a renamed or misspelt YAML key must not be ignored silently."""

    model_config = ConfigDict(extra="forbid")


class ScheduleCfg(StrictModel):
    cron: str = "0 7,13,19 * * *"
    timezone: str = "Europe/Berlin"

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, v: str) -> str:
        # fail at config load, not at server start (CronTrigger.from_crontab raises ValueError)
        from apscheduler.triggers.cron import CronTrigger

        try:
            CronTrigger.from_crontab(v)
        except ValueError as exc:
            raise ValueError(f"schedule.cron is not a valid crontab: {v!r} ({exc})") from exc
        return v

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, v: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"schedule.timezone is not a known IANA timezone: {v!r}") from exc
        return v


class ArbeitsagenturCfg(StrictModel):
    enabled: bool = True
    # None: no window, fetch the full open stock for each query (liveness signal).
    veroeffentlicht_seit_days: int | None = Field(default=None, ge=1, le=100)
    page_size: int = Field(default=100, gt=0)
    max_pages: int = Field(default=10, ge=1)
    # None: every target title is searched (API source, no rate limit).
    max_titles: int | None = Field(default=None, ge=0)
    # None: no cap on description fetches per run.
    detail_max_per_run: int | None = Field(default=None, ge=0)


class JobSpyCfg(StrictModel):
    enabled: bool = True
    sites: list[str] = Field(default_factory=lambda: ["indeed"])
    results_wanted: int = Field(default=50, gt=0)
    hours_old: int = Field(default=168, gt=0)
    max_titles: int = Field(default=3, ge=0)
    search_delay_s: float = Field(default=15.0, ge=0)
    proxies: list[str] = Field(default_factory=list)

    @field_validator("sites")
    @classmethod
    def _no_linkedin(cls, sites: list[str]) -> list[str]:
        if "linkedin" in sites:
            raise ValueError("linkedin is handled by sources.linkedin; remove it from jobspy.sites")
        if not sites:
            raise ValueError("jobspy.sites must not be empty (e.g. [indeed])")
        return sites


class LinkedInCfg(StrictModel):
    enabled: bool = True
    results_wanted: int = Field(default=50, gt=0)
    hours_old: int = Field(default=168, gt=0)
    max_titles: int = Field(default=3, ge=0)
    search_delay_s: float = Field(default=15.0, ge=0)
    detail_max_per_run: int = Field(default=100, ge=0)
    proxies: list[str] = Field(default_factory=list)


class GreenhouseCfg(StrictModel):
    enabled: bool = True
    boards: list[str] = Field(default_factory=list)


class LeverCfg(StrictModel):
    enabled: bool = True
    companies: list[str] = Field(default_factory=list)


class PersonioCfg(StrictModel):
    enabled: bool = True
    companies: list[str] = Field(default_factory=list)


class KarriereBwCfg(StrictModel):
    # Regional public-sector portal (Land Baden-Württemberg), BW postings only:
    # off by default so a user outside BW never crawls a portal outside their area.
    enabled: bool = False
    # The API pages 5 listings at a time; 60 pages cover 300 listings.
    max_pages: int = Field(default=60, ge=1)
    # None: no cap on description fetches per run.
    detail_max_per_run: int | None = Field(default=None, ge=0)


class StellenanzeigenCfg(StrictModel):
    enabled: bool = True
    max_titles: int = Field(default=3, ge=0)
    max_pages: int = Field(default=3, ge=1)
    search_delay_s: float = Field(default=5.0, ge=0)
    detail_max_per_run: int = Field(default=40, ge=0)


class XingCfg(StrictModel):
    enabled: bool = True
    max_titles: int = Field(default=3, ge=0)
    max_pages: int = Field(default=3, ge=1)
    search_delay_s: float = Field(default=3.0, ge=0)
    detail_max_per_run: int = Field(default=40, ge=0)


class SourcesCfg(StrictModel):
    arbeitsagentur: ArbeitsagenturCfg = Field(default_factory=ArbeitsagenturCfg)
    jobspy: JobSpyCfg = Field(default_factory=JobSpyCfg)
    linkedin: LinkedInCfg = Field(default_factory=LinkedInCfg)
    greenhouse: GreenhouseCfg = Field(default_factory=GreenhouseCfg)
    lever: LeverCfg = Field(default_factory=LeverCfg)
    personio: PersonioCfg = Field(default_factory=PersonioCfg)
    karriere_bw: KarriereBwCfg = Field(default_factory=KarriereBwCfg)
    stellenanzeigen: StellenanzeigenCfg = Field(default_factory=StellenanzeigenCfg)
    xing: XingCfg = Field(default_factory=XingCfg)


class GhostCfg(StrictModel):
    gone_after_days: int = Field(default=7, ge=1)
    scraper_gone_after_days: int = Field(default=45, ge=1)
    gone_after_misses: int = Field(default=2, ge=1)


class LLMCfg(StrictModel):
    enabled: bool = True
    concurrency: int = Field(default=2, ge=1)
    max_jobs_per_run: int | None = Field(default=50, ge=0)  # 0 = no LLM calls, None = no cap
    # Upper bound for the "assess all" batch button in the web UI; null = all candidates.
    batch_max_jobs: int | None = None
    timeout_s: float = Field(default=180.0, gt=0)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    response_format: Literal["json_schema", "json_object", "none"] = "json_schema"
    # Thinking control, sent via extra_body chat_template_kwargs.
    #   thinking_level is a free-form string (any value the user likes):
    #     - null (default): send nothing, server default applies
    #     - "disabled"/"off"/"false"/"no"/"none": enable_thinking false
    #     - "low"/"medium"/"high": enable_thinking true + thinking_budget
    #       (low=1024, medium=4096, high=0/unlimited; approximate)
    #     - any other value (e.g. "on", "xhigh"): enable_thinking true, no budget
    #       (server picks the budget)
    #   YAML 1.1 reads on/off/yes/no/true/false as booleans; they map to "on"/"off".
    # Think blocks are stripped from replies regardless.
    thinking_level: str | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)

    @field_validator("thinking_level", mode="before")
    @classmethod
    def _bool_level(cls, v: object) -> object:
        if isinstance(v, bool):
            return "on" if v else "off"
        return v


class NotifyCfg(StrictModel):
    min_score: float = Field(default=75.0, ge=0.0, le=100.0)
    max_per_run: int = Field(default=20, ge=0)


class KununuCfg(StrictModel):
    enabled: bool = True
    score_above: float = Field(default=50.0, ge=0.0, le=100.0)  # strict ">": LLM-rated jobs with final_score > this
    max_companies_per_run: int = Field(default=20, ge=0)
    max_estimates_per_run: int = Field(default=50, ge=0)
    refresh_days: int = Field(default=30, ge=1)  # re-look-up a company after this many days
    request_delay_s: float = Field(default=3.0, ge=0)
    token_wait_s: int = Field(default=600, ge=0)  # manual runs wait this long for a fresh token; 0: never wait


class AppConfig(StrictModel):
    schedule: ScheduleCfg = Field(default_factory=ScheduleCfg)
    sources: SourcesCfg = Field(default_factory=SourcesCfg)
    ghost: GhostCfg = Field(default_factory=GhostCfg)
    llm: LLMCfg = Field(default_factory=LLMCfg)
    notify: NotifyCfg = Field(default_factory=NotifyCfg)
    kununu: KununuCfg = Field(default_factory=KununuCfg)


def load_config(data_dir: Path) -> AppConfig:
    """Load <data_dir>/config.yaml; fall back to the packaged default."""
    path = data_dir / "config.yaml"
    if not path.exists():
        path = DEFAULTS_DIR / "config.yaml"
    with path.open("rb") as fh:
        raw = yaml.safe_load(fh) or {}
    if not isinstance(raw, dict):
        raise ValueError(  # noqa: TRY004 - pydantic ValidationError is a ValueError too
            f"{path}: config must be a YAML mapping, got {type(raw).__name__}")
    return AppConfig.model_validate(raw)