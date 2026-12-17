"""Ergo is offered on an explicit transport; no test contacts a model endpoint."""

import json
from unittest.mock import Mock

import pytest

from chat.backend.agent.ergo import ERGO_GLOBAL_PROFILE, ERGO_OPENROUTER_ID, ERGO_US_PROFILE
from chat.backend.agent.model_mapper import ModelMapper
from chat.backend.agent.providers.bedrock_provider import BedrockProvider
from chat.backend.agent.providers.openrouter_provider import OpenRouterProvider
from chat.backend.agent.utils.chat_context_manager import ChatContextManager
from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker
from chat.backend.agent.utils.model_cutoff_manager import ModelCutoffManager
from routes import llm_config


@pytest.mark.parametrize(("mode", "region", "source", "expected"), [
    ("bedrock", "us-east-1", None, ERGO_US_PROFILE),
    ("direct", "us-west-2", None, ERGO_US_PROFILE),
    ("bedrock", None, "us-east-2", ERGO_US_PROFILE),
    ("bedrock", "eu-west-1", "us-east-1", None),
    ("bedrock", "ap-northeast-1", None, None),
    ("bedrock", "us-gov-west-1", None, None),
    ("bedrock", "global", "eu-west-1", ERGO_GLOBAL_PROFILE),
    ("bedrock", "global", "ap-east-1", None),
    ("direct", None, "us-east-1", None),  # Region alone configures cloud connectors, not a model.
    ("ollama", "us-east-1", None, None),
    ("openrouter", "eu-west-1", None, ERGO_OPENROUTER_ID),
])
def test_picker_offers_only_configured_route(monkeypatch, mode, region, source, expected):
    monkeypatch.delenv("BEDROCK_REGION", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    env = {}
    if region:
        env["BEDROCK_REGION"] = region
    if source:
        env["AWS_DEFAULT_REGION"] = source
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    registry = Mock()
    registry.get_provider.return_value = BedrockProvider()
    monkeypatch.setattr(llm_config, "get_registry", lambda: registry)
    ids = llm_config.picker_extra_model_ids(mode, llm_config.picker_prefixes(mode, env))
    if expected and expected != ERGO_OPENROUTER_ID:
        expected = f"bedrock/{expected}"
    assert [model for model in ids if "ergo" in model] == ([expected] if expected else [])


@pytest.mark.parametrize("profile,expected", [(ERGO_US_PROFILE, 5.808), (ERGO_GLOBAL_PROFILE, 5.28)])
@pytest.mark.parametrize("prefix", ["bedrock/", ""])
def test_native_and_picker_labels_use_profile_price_and_capabilities(monkeypatch, profile, prefix, expected):
    # 1M fresh input + 1M cache reads + 1M cache writes + 1M output. An explicit
    # profile sets the price even when the deployment's default region differs.
    monkeypatch.setenv("BEDROCK_REGION", "us-east-1" if profile == ERGO_GLOBAL_PROFILE else "global")
    model = prefix + profile
    assert ModelMapper.detect_provider(model) == "bedrock"
    assert ChatContextManager.get_context_limit(model) == 950000
    info = ModelCutoffManager().get_model_info(model)
    assert info.knowledge_cutoff.strftime("%Y-%m") == "2026-06"
    assert info.supports_reasoning
    assert not info.supports_vision
    cost = LLMUsageTracker.calculate_cost(3_000_000, 1_000_000, model, provider_mode="bedrock",
                                          cached_input_tokens=1_000_000, cache_write_tokens=1_000_000)
    assert cost == pytest.approx(expected)


def test_openrouter_catalog_and_price(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert ModelMapper.detect_provider(ERGO_OPENROUTER_ID) == "openrouter"
    assert ERGO_OPENROUTER_ID in ModelMapper.get_supported_models_for_provider("openrouter")
    assert ChatContextManager.get_context_limit(ERGO_OPENROUTER_ID) == 950000
    cost = LLMUsageTracker.calculate_cost(2_000_000, 1_000_000, ERGO_OPENROUTER_ID,
                                          provider_mode="openrouter", cached_input_tokens=1_000_000)
    assert cost == pytest.approx(4.03)


def test_native_stream_binds_a_named_tool_and_sends_profile(monkeypatch):
    # Lightweight CI stubs the optional SDKs. In the server environment exercise
    # the actual pinned LangChain serializer and intercept only the AWS client.
    pytest.importorskip("langchain_aws.chat_models.bedrock_converse")
    monkeypatch.delenv("BEDROCK_BASE_URL", raising=False)
    monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
    client = Mock()
    client.converse_stream.return_value = {"stream": [
        {"messageStart": {"role": "assistant"}},
        {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "Healthy"}}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}},
    ]}
    model = BedrockProvider().get_chat_model(f"bedrock/{ERGO_US_PROFILE}", streaming=True,
                                             client=client, bedrock_client=Mock())
    tool = {"name": "lookup_status", "description": "Read service status",
            "parameters": {"type": "object", "properties": {}}}
    bound = model.bind_tools([tool], tool_choice="lookup_status")
    assert any(chunk.text == "Healthy" for chunk in list(bound.stream("How is the service?")))
    request = client.converse_stream.call_args.kwargs
    assert request["modelId"] == ERGO_US_PROFILE
    assert request["inferenceConfig"]["maxTokens"] == 8192
    assert request["toolConfig"]["toolChoice"] == {"tool": {"name": "lookup_status"}}
    client.converse.assert_not_called()


@pytest.mark.parametrize("gateway", [False, True])
def test_openai_compatible_wire_request_keeps_route_and_caller_budget(monkeypatch, gateway):
    pytest.importorskip("langchain_openai.chat_models.base")
    import httpx

    monkeypatch.setenv("BEDROCK_BASE_URL", "https://gateway.example.invalid/v1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only")
    provider = BedrockProvider() if gateway else OpenRouterProvider()
    model_id = f"bedrock/{ERGO_GLOBAL_PROFILE}" if gateway else ERGO_OPENROUTER_ID
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"id": "test", "object": "chat.completion", "created": 1,
                              "model": "test", "choices": [{"index": 0, "finish_reason": "stop",
                              "message": {"role": "assistant", "content": "OK"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        model = provider.get_chat_model(model_id, http_client=client, max_tokens=9000)
        assert model.invoke("Status?").content == "OK"
    request, = requests
    assert request.url.host == ("gateway.example.invalid" if gateway else "openrouter.ai")
    body = json.loads(request.content)
    assert body["model"] == (ERGO_GLOBAL_PROFILE if gateway else ERGO_OPENROUTER_ID)
    assert body["max_completion_tokens"] == 9000
