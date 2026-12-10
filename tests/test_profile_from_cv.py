"""Tests for CV-based profile drafting."""



import httpx
import respx

from stellenradar.config import AppConfig, Settings
from stellenradar.llm.client import LLMClient
from stellenradar.llm.profile_from_cv import ProfileDraft, draft_profile

CHAT_URL = "https://llm.test/v1/chat/completions"

DRAFT = ProfileDraft(
    target_titles=["Python Entwickler"],
    seniority=["mid"],
    must_have=["Python"],
)


def _settings() -> Settings:
    return Settings(LLM_BASE_URL="https://llm.test/v1", LLM_API_KEY="k", LLM_MODEL="m", _env_file=None)


def _client() -> LLMClient:
    return LLMClient(_settings(), AppConfig())


def _mock_draft(draft: ProfileDraft) -> None:
    respx.post(CHAT_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": draft.model_dump_json()}, "finish_reason": "stop"}
                ],
            },
        )
    )


@respx.mock
def test_draft_without_location_yields_empty_locations():
    _mock_draft(DRAFT)
    profile = draft_profile(_client(), "cv text")
    assert profile.locations == []


@respx.mock
def test_wo_and_radius_fill_locations():
    _mock_draft(DRAFT)
    profile = draft_profile(_client(), "cv text", search_wo="Berlin", search_umkreis_km=30)
    assert [(loc.wo, loc.umkreis_km) for loc in profile.locations] == [("Berlin", 30)]


@respx.mock
def test_wo_defaults_radius_to_50():
    _mock_draft(DRAFT)
    profile = draft_profile(_client(), "cv text", search_wo="München")
    assert profile.locations[0].umkreis_km == 50