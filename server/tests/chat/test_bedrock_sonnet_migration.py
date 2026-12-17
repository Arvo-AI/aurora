"""The 5.5 picker targets Bedrock; existing 4.5 pins keep their old meaning."""
from unittest.mock import Mock

import pytest

from chat.backend.agent.bedrock_sonnet import SONNET_55_PICK
from chat.backend.agent.model_mapper import ModelMapper
from chat.backend.agent.providers.bedrock_provider import BedrockProvider
from chat.backend.agent.utils.chat_context_manager import ChatContextManager
from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker
from chat.backend.agent.utils.model_cutoff_manager import ModelCutoffManager


@pytest.mark.parametrize("region,geo", [
    ("eu-west-1", "eu"), ("us-east-1", "us"), ("ca-central-1", "ca"),
    ("ap-northeast-1", "jp"), ("ap-southeast-4", "au"), ("us-gov-west-1", "us-gov"),
    ("global", "global"),
])
def test_picker_and_clean_model_resolve_to_the_same_profile(monkeypatch, region, geo):
    monkeypatch.setenv("BEDROCK_REGION", region)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    provider = BedrockProvider()
    expected = f"{geo}.anthropic.claude-sonnet-5-5"
    assert SONNET_55_PICK in provider.get_supported_models()
    assert ModelMapper.detect_provider(SONNET_55_PICK) == "bedrock"
    assert provider.get_native_model_name(SONNET_55_PICK) == expected
    assert provider.get_native_model_name("anthropic/claude-sonnet-5.5") == expected
    assert provider.get_native_model_name(f"bedrock/{expected}") == expected


def test_region_without_a_geo_profile_does_not_leave_the_geography(monkeypatch):
    monkeypatch.setenv("BEDROCK_REGION", "ap-south-1")
    provider = BedrockProvider()
    assert SONNET_55_PICK not in provider.get_supported_models()
    with pytest.raises(ValueError, match="No geographic Sonnet 5.5 profile"):
        provider.get_native_model_name(SONNET_55_PICK)


def test_old_sonnet_pin_is_not_upgraded(monkeypatch):
    monkeypatch.setenv("BEDROCK_REGION", "eu-west-1")
    provider = BedrockProvider()
    old = "eu.anthropic.claude-sonnet-4-5-20250929-v1:0"
    assert provider.get_native_model_name("anthropic/claude-sonnet-4.5") == old
    assert provider.get_native_model_name(f"bedrock/{old}") == old


@pytest.mark.parametrize("model,expected", [
    (SONNET_55_PICK, 11.11), ("bedrock/eu.anthropic.claude-sonnet-5-5", 11.11),
    ("eu.anthropic.claude-sonnet-5-5", 11.11), ("bedrock/global.anthropic.claude-sonnet-5-5", 10.1),
])
def test_catalog_matches_the_profile_even_in_direct_mode(monkeypatch, model, expected):
    monkeypatch.setenv("BEDROCK_REGION", "eu-west-1")
    assert ChatContextManager.get_context_limit(model) == 950000
    info = ModelCutoffManager().get_model_info(model)
    assert info.knowledge_cutoff.strftime("%Y-%m") == "2026-06"
    cost = LLMUsageTracker.calculate_cost(1_000_000, 1_000_000, model,
                                          provider_mode="direct", cached_input_tokens=1_000_000)
    assert cost == pytest.approx(expected)


@pytest.mark.parametrize("region,geo", [("eu-west-1", "eu"), ("ca-central-1", "ca")])
def test_real_sdk_serializes_sonnet_request(monkeypatch, region, geo):
    pytest.importorskip("langchain_aws.chat_models.bedrock_converse")
    monkeypatch.setenv("BEDROCK_REGION", region)
    monkeypatch.delenv("BEDROCK_BASE_URL", raising=False)
    runtime = Mock()
    runtime.converse_stream.return_value = {"stream": [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "OK"}}},
        {"contentBlockStop": {"contentBlockIndex": 0}}, {"messageStop": {"stopReason": "end_turn"}},
    ]}
    model = BedrockProvider().get_chat_model(SONNET_55_PICK, client=runtime, bedrock_client=Mock())
    tool = {"name": "lookup_status", "description": "Read service status",
            "parameters": {"type": "object", "properties": {}}}
    assert model.supports_tool_choice_values == ("auto",)
    chunks = list(model.bind_tools([tool], tool_choice="auto").stream("Status?"))
    assert any(chunk.text == "OK" for chunk in chunks)
    request = runtime.converse_stream.call_args.kwargs
    assert request["modelId"] == f"{geo}.anthropic.claude-sonnet-5-5"
    assert request["inferenceConfig"] == {"maxTokens": 8192}
    assert request["toolConfig"]["toolChoice"] == {"auto": {}}
    runtime.converse.assert_not_called()
