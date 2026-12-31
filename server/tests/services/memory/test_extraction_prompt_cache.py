"""The memory extraction loop marks its prompt as cacheable where Bedrock serves it."""

from types import SimpleNamespace

from services.memory import collector


def _served_by(monkeypatch, style):
    import chat.backend.agent.providers as providers

    def provider_for(model, mode=None):
        if isinstance(style, Exception):
            raise style
        return SimpleNamespace(prompt_cache_style=lambda _model: style)

    monkeypatch.setattr(providers, "get_registry", lambda: SimpleNamespace(get_provider_for_model=provider_for))


def test_bedrock_turns_are_cached_and_no_other_provider_is_marked(monkeypatch):
    import chat.backend.agent.middleware as middleware

    monkeypatch.setattr(middleware, "BedrockPromptCacheMiddleware", lambda: "cache points")
    _served_by(monkeypatch, "bedrock")
    assert collector._prompt_cache_middleware("anthropic/claude-haiku-5.5") == ["cache points"]
    for other in ("anthropic", None, RuntimeError("no provider")):
        _served_by(monkeypatch, other)
        assert collector._prompt_cache_middleware("anthropic/claude-haiku-5.5") == []


def test_the_extraction_agent_is_built_with_the_cache_middleware(monkeypatch):
    built = {}

    def create_agent(**kwargs):
        built.update(kwargs)
        return SimpleNamespace(invoke=lambda *_a, **_k: None)

    monkeypatch.setattr(collector, "create_agent", create_agent)
    monkeypatch.setattr(collector, "create_chat_model", lambda *_a, **_k: "llm")
    monkeypatch.setattr(collector, "build_memory_tools", lambda *_a, **_k: [])
    monkeypatch.setattr(collector, "_prompt_cache_middleware", lambda model: ["cache", model])
    monkeypatch.setattr(collector.ChatContextManager, "_format_messages_for_summary", lambda _m: "talk")
    collector._run_extraction_agent([], "index", "u1", "s1", "[t]")
    assert built["middleware"] == ["cache", collector.ModelConfig.MAIN_MODEL]
