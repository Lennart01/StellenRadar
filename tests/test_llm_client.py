import json

import httpx
import pytest
import respx
from pydantic import BaseModel

from stellenradar.config import AppConfig, Settings
from stellenradar.llm.client import LLMClient, LLMOutputError

CHAT_URL = "https://llm.test/v1/chat/completions"


class Small(BaseModel):
    ok: bool
    model: str


VALID = json.dumps({"ok": True, "model": "test-model"})


def _settings() -> Settings:
    return Settings(LLM_BASE_URL="https://llm.test/v1", LLM_API_KEY="k", LLM_MODEL="test-model", _env_file=None)


def _client(cfg_overrides: dict | None = None) -> LLMClient:
    cfg = AppConfig()
    if cfg_overrides:
        cfg.llm = cfg.llm.model_copy(update=cfg_overrides)
    return LLMClient(_settings(), cfg)


def _completion(content: str) -> dict:
    return {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
    }


@respx.mock
def test_think_block_stripped_and_parsed():
    respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(f"<think>x</think>{VALID}")))
    result = _client().chat_json([{"role": "user", "content": "hi"}], Small)
    assert result.ok is True
    assert result.model == "test-model"


@respx.mock
def test_invalid_then_valid_retries_once():
    route = respx.post(CHAT_URL)
    route.mock(
        side_effect=[
            httpx.Response(200, json=_completion("not json at all")),
            httpx.Response(200, json=_completion(VALID)),
        ]
    )
    result = _client().chat_json([{"role": "user", "content": "hi"}], Small)
    assert result.ok is True
    assert route.call_count == 2
    # retry message included
    second_req = json.loads(route.calls[1].request.content)
    assert any("invalid" in m.get("content", "") for m in second_req["messages"])


@respx.mock
def test_two_invalid_replies_raise():
    respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion("nope")))
    with pytest.raises(LLMOutputError):
        _client().chat_json([{"role": "user", "content": "hi"}], Small)


@respx.mock
def test_response_format_modes():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client({"response_format": "json_schema"}).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["name"] == "Small"
    assert "strict" not in body["response_format"]["json_schema"]

    route.reset()
    _client({"response_format": "json_object"}).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert body["response_format"] == {"type": "json_object"}

    route.reset()
    _client({"response_format": "none"}).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert "response_format" not in body


@respx.mock
def test_extra_body_passthrough():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client({"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}).chat_json(
        [{"role": "user", "content": "hi"}], Small
    )
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


@respx.mock
def test_enable_thinking_true_sends_chat_template_kwargs():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client({"enable_thinking": True}).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": True}


@respx.mock
def test_enable_thinking_null_sends_nothing():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client({"enable_thinking": None}).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert "chat_template_kwargs" not in body


@respx.mock
def test_enable_thinking_overrides_extra_body():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client(
        {
            "enable_thinking": True,
            "extra_body": {"chat_template_kwargs": {"enable_thinking": False}, "top_k": 40},
        }
    ).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["top_k"] == 40


@respx.mock
def test_enable_thinking_applies_to_chat_text():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion("<think>hmm</think>hi")))
    _client({"enable_thinking": True}).chat_text([{"role": "user", "content": "yo"}])
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": True}


@respx.mock
def test_thinking_level_disabled():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client({"thinking_level": "disabled"}).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


@respx.mock
def test_thinking_level_low_medium_high_budgets():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    expected = {"low": 1024, "medium": 4096, "high": 0}
    for level, budget in expected.items():
        route.calls.clear()
        _client({"thinking_level": level}).chat_json([{"role": "user", "content": "hi"}], Small)
        body = json.loads(route.calls[0].request.content)
        assert body["chat_template_kwargs"] == {"enable_thinking": True, "thinking_budget": budget}


@respx.mock
def test_enable_thinking_overrides_thinking_level():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client({"thinking_level": "high", "enable_thinking": False}).chat_json(
        [{"role": "user", "content": "hi"}], Small
    )
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


@respx.mock
def test_thinking_level_merges_with_extra_body():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client(
        {
            "thinking_level": "medium",
            "extra_body": {"chat_template_kwargs": {"preserve_thinking": True}, "top_k": 40},
        }
    ).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": True, "thinking_budget": 4096, "preserve_thinking": True}
    assert body["top_k"] == 40


@respx.mock
def test_unknown_thinking_level_enables_without_budget():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client({"thinking_level": "xhigh"}).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": True}


@respx.mock
def test_thinking_level_is_case_and_space_insensitive():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion(VALID)))
    _client({"thinking_level": "  Disabled "}).chat_json([{"role": "user", "content": "hi"}], Small)
    body = json.loads(route.calls[0].request.content)
    assert body["chat_template_kwargs"] == {"enable_thinking": False}


def test_arbitrary_thinking_level_accepted_by_config():
    from stellenradar.config import LLMCfg

    assert LLMCfg(thinking_level="xhigh").thinking_level == "xhigh"
    assert LLMCfg(thinking_level="ultra-max").thinking_level == "ultra-max"


@respx.mock
def test_chat_text_strips_think():
    respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion("<think>hmm</think>hello")))
    assert _client().chat_text([{"role": "user", "content": "hi"}]) == "hello"


def _completion_with(choices: list[dict]) -> dict:
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "test-model", "choices": choices}


def _truncated() -> dict:
    return _completion_with(
        [{"index": 0, "message": {"role": "assistant", "content": VALID[:5]}, "finish_reason": "length"}]
    )


@respx.mock
def test_empty_choices_raise_llm_output_error():
    respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_completion_with([])))
    with pytest.raises(LLMOutputError, match="no choices"):
        _client().chat_json([{"role": "user", "content": "hi"}], Small)


@respx.mock
def test_truncated_reply_raises_without_retry():
    route = respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_truncated()))
    with pytest.raises(LLMOutputError, match="truncated"):
        _client().chat_json([{"role": "user", "content": "hi"}], Small)
    assert route.call_count == 1


@respx.mock
def test_truncated_text_reply_raises():
    respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_truncated()))
    with pytest.raises(LLMOutputError, match="truncated"):
        _client().chat_text([{"role": "user", "content": "hi"}])
