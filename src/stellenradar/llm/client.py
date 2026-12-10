"""LLM client for custom OpenAI-compatible endpoints."""

from __future__ import annotations

import json
import re
from typing import ClassVar, TypeVar

from openai import OpenAI
from pydantic import BaseModel, ValidationError

from ..config import AppConfig, Settings

T = TypeVar("T", bound=BaseModel)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class LLMOutputError(RuntimeError):
    """The model returned output that could not be parsed/validated after retry."""


def _strip_think(text: str) -> str:
    return _THINK_RE.sub("", text).strip()


def _content(resp) -> str:
    """Reply text of a completion; raises LLMOutputError for empty or truncated replies."""
    if not resp.choices:
        raise LLMOutputError("LLM returned no choices")
    choice = resp.choices[0]
    if choice.finish_reason == "length":
        raise LLMOutputError("LLM output truncated (finish_reason=length)")
    return _strip_think(choice.message.content or "")


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` onto `base` (override wins on conflicts)."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class LLMClient:
    def __init__(self, settings: Settings, cfg: AppConfig) -> None:
        if not settings.LLM_BASE_URL or not settings.LLM_MODEL:
            raise ValueError("LLM_BASE_URL and LLM_MODEL must be set")
        self._model = settings.LLM_MODEL
        self._cfg = cfg.llm
        self._client = OpenAI(
            base_url=settings.LLM_BASE_URL,
            api_key=settings.LLM_API_KEY,
            timeout=self._cfg.timeout_s,
            max_retries=2,
        )

    @property
    def model(self) -> str:
        return self._model

    def _response_format(self, schema_model: type[BaseModel] | None) -> dict | None:
        mode = self._cfg.response_format
        if mode == "none" or schema_model is None:
            return None
        if mode == "json_object":
            return {"type": "json_object"}
        return {
            "type": "json_schema",
            "json_schema": {
                "name": schema_model.__name__,
                "schema": schema_model.model_json_schema(),
            },
        }

    # Known thinking levels -> thinking_budget (tokens); 0 = unlimited. Levels
    # outside this map still enable thinking, just without a budget hint.
    _THINKING_BUDGETS: ClassVar[dict[str, int]] = {"low": 1024, "medium": 4096, "high": 0}
    _THINKING_OFF: ClassVar[frozenset[str]] = frozenset({"disabled", "off", "false", "no", "none"})

    def _thinking_kwargs(self) -> dict | None:
        """chat_template_kwargs from thinking_level / enable_thinking, or None."""
        if self._cfg.enable_thinking is not None:
            return {"enable_thinking": self._cfg.enable_thinking}
        level = self._cfg.thinking_level
        if level is None:
            return None
        key = level.strip().casefold()
        if key in self._THINKING_OFF:
            return {"enable_thinking": False}
        if key in self._THINKING_BUDGETS:
            return {"enable_thinking": True, "thinking_budget": self._THINKING_BUDGETS[key]}
        # Unknown level (e.g. "xhigh"): enable thinking, let the server decide.
        return {"enable_thinking": True}

    def _extra_body(self) -> dict | None:
        """extra_body config with the thinking knobs applied."""
        body = dict(self._cfg.extra_body)
        thinking = self._thinking_kwargs()
        if thinking is not None:
            body = _deep_merge(body, {"chat_template_kwargs": thinking})
        return body or None

    def _chat(self, messages: list[dict]) -> str:
        kwargs: dict = {
            "model": self._model,
            "messages": messages,
            "temperature": self._cfg.temperature,
        }
        extra = self._extra_body()
        if extra:
            kwargs["extra_body"] = extra
        resp = self._client.chat.completions.create(**kwargs)
        return _content(resp)

    def chat_text(self, messages: list[dict]) -> str:
        """Plain-text completion (think blocks stripped)."""
        return self._chat(messages)

    def chat_json(self, messages: list[dict], schema_model: type[T]) -> T:
        """Structured completion with one retry on invalid output."""
        msgs = list(messages)
        rf = self._response_format(schema_model)
        last_err: Exception | None = None
        for attempt in range(2):
            kwargs: dict = {
                "model": self._model,
                "messages": msgs,
                "temperature": self._cfg.temperature,
            }
            if rf is not None:
                kwargs["response_format"] = rf
            extra = self._extra_body()
            if extra:
                kwargs["extra_body"] = extra
            try:
                resp = self._client.chat.completions.create(**kwargs)
                content = _content(resp)  # LLMOutputError (truncation, no choices) is not retried
                start = content.find("{")
                end = content.rfind("}")
                if start == -1 or end <= start:
                    raise json.JSONDecodeError("no JSON object in reply", content, 0)
                return schema_model.model_validate_json(content[start : end + 1])
            except (ValidationError, json.JSONDecodeError) as exc:
                last_err = exc
                msgs = msgs + [
                    {"role": "user", "content": f"Your previous answer was invalid: {exc}. Reply with JSON only matching the schema."}
                ]
        raise LLMOutputError(f"invalid LLM output after retry: {last_err!r}")