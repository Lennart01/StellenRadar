"""Settings and YAML-backed app config."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULTS_DIR = Path(__file__).parent / "defaults"


class Settings(BaseSettings):
    """Environment-backed settings (.env supported)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    LLM_BASE_URL: str | None = None
    LLM_API_KEY: str = "none"
    LLM_MODEL: str | None = None
    DISCORD_WEBHOOK_URL: str | None = None
    STELLENRADAR_DATA_DIR: Path = Path("data")

    @property
    def data_dir(self) -> Path:
        return self.STELLENRADAR_DATA_DIR


class ScheduleCfg(BaseModel):
    cron: str = "0 7,13,19 * * *"
    timezone: str = "Europe/Berlin"


class ArbeitsagenturCfg(BaseModel):
    enabled: bool = True
    # None: no window, fetch the full open stock for each query (liveness signal).
    veroeffentlicht_seit_days: int | None = Field(default=None, ge=1, le=100)
    page_size: int = 100
    max_pages: int = 10


class JobSpyCfg(BaseModel):
    enabled: bool = True
    sites: list[str] = Field(default_factory=lambda: ["indeed"])
    results_wanted: int = 50
    hours_old: int = 168
    max_title_queries: int = 3
    search_delay_s: float = 15.0
    proxies: list[str] = Field(default_factory=list)

    @field_validator("sites")
    @classmethod
    def _no_linkedin(cls, sites: list[str]) -> list[str]:
        if "linkedin" in sites:
            raise ValueError("linkedin is handled by sources.linkedin; remove it from jobspy.sites")
        return sites


class LinkedInCfg(BaseModel):
    enabled: bool = True
    results_wanted: int = 50
    hours_old: int = 168
    max_title_queries: int = 3
    detail_max_per_run: int = 100
    proxies: list[str] = Field(default_factory=list)



class GreenhouseCfg(BaseModel):
    enabled: bool = True
    boards: list[str] = Field(default_factory=list)


class LeverCfg(BaseModel):
    enabled: bool = True
    companies: list[str] = Field(default_factory=list)


class PersonioCfg(BaseModel):
    enabled: bool = True
    companies: list[str] = Field(default_factory=list)


class SourcesCfg(BaseModel):
    arbeitsagentur: ArbeitsagenturCfg = Field(default_factory=ArbeitsagenturCfg)
    jobspy: JobSpyCfg = Field(default_factory=JobSpyCfg)
    linkedin: LinkedInCfg = Field(default_factory=LinkedInCfg)
    greenhouse: GreenhouseCfg = Field(default_factory=GreenhouseCfg)
    lever: LeverCfg = Field(default_factory=LeverCfg)
    personio: PersonioCfg = Field(default_factory=PersonioCfg)


class GhostCfg(BaseModel):
    gone_after_days: int = 7
    scraper_gone_after_days: int = 45


class LLMCfg(BaseModel):
    enabled: bool = True
    concurrency: int = 2
    max_jobs_per_run: int = 50
    # Upper bound for the "assess all" batch button in the web UI; null = all candidates.
    batch_max_jobs: int | None = None
    timeout_s: float = 180
    temperature: float = 0.2
    response_format: Literal["json_schema", "json_object", "none"] = "json_schema"
    # Thinking control, sent via extra_body chat_template_kwargs.
    #   thinking_level is a free-form string (any value the user likes):
    #     - null (default): send nothing, server default applies
    #     - "disabled"/"off"/"false"/"no"/"none": enable_thinking false
    #     - "low"/"medium"/"high": enable_thinking true + thinking_budget
    #       (low=1024, medium=4096, high=0/unlimited; approximate)
    #     - any other value (e.g. "xhigh"): enable_thinking true, no budget
    #       (server picks the budget)
    #   enable_thinking: bool | null overrides thinking_level when set.
    # Think blocks are stripped from replies regardless.
    thinking_level: str | None = None
    enable_thinking: bool | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)


class ScoringCfg(BaseModel):
    keyword_weight: float = 0.3
    llm_weight: float = 0.7


class NotifyCfg(BaseModel):
    min_score: float = 75.0
    max_per_run: int = 20


class AppConfig(BaseModel):
    schedule: ScheduleCfg = Field(default_factory=ScheduleCfg)
    sources: SourcesCfg = Field(default_factory=SourcesCfg)
    ghost: GhostCfg = Field(default_factory=GhostCfg)
    llm: LLMCfg = Field(default_factory=LLMCfg)
    scoring: ScoringCfg = Field(default_factory=ScoringCfg)
    notify: NotifyCfg = Field(default_factory=NotifyCfg)


def load_config(data_dir: Path) -> AppConfig:
    """Load <data_dir>/config.yaml; fall back to the packaged default."""
    path = data_dir / "config.yaml"
    if path.exists():
        with path.open("rb") as fh:
            raw = yaml.safe_load(fh) or {}
        return AppConfig.model_validate(raw)
    with (DEFAULTS_DIR / "config.yaml").open("rb") as fh:
        raw = yaml.safe_load(fh) or {}
    return AppConfig.model_validate(raw)