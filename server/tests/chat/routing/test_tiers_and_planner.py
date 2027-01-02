"""Which models a given install routes between, and which runs are routed."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from chat.backend.agent.routing import planner
from chat.backend.agent.routing.config import RoutingSettings, apply_overrides, settings_from_env
from chat.backend.agent.routing.plan import PlanMode
from chat.backend.agent.routing.tiers import resolve_tiers

ON = RoutingSettings(enabled=True)


def _bedrock(model: str) -> str | None:
    """What a Bedrock-only install would call for ``model``."""
    prefix, _, name = model.partition("/")
    if prefix == "bedrock":
        return f"bedrock:{name}"
    if prefix == "anthropic":
        return "bedrock:us.anthropic." + name.replace(".", "-")
    return None


def _same(model: str) -> str:
    return model


def test_rca_already_on_the_small_model_is_not_moved_to_a_larger_one():
    tiers = resolve_tiers(
        ON, provider_mode="bedrock", configured_model="anthropic/claude-haiku-5.5", serving=_bedrock, env={}
    )
    assert not tiers.available
    assert "claude-haiku-5.5" in tiers.unavailable_reason


def test_native_spelling_of_the_small_model_is_recognised_as_the_small_model():
    # Reported on the PR: with the native id as RCA_MODEL, Haiku ended up on
    # both sides and reviewed its own work.
    tiers = resolve_tiers(
        ON,
        provider_mode="bedrock",
        configured_model="bedrock/us.anthropic.claude-haiku-5-5",
        serving=_bedrock,
        env={},
    )
    assert not tiers.available


def test_a_larger_model_for_conclusions_is_the_operators_explicit_choice():
    settings = RoutingSettings(enabled=True, strong_model="anthropic/claude-opus-5.5")
    tiers = resolve_tiers(
        settings,
        provider_mode="bedrock",
        configured_model="bedrock/us.anthropic.claude-haiku-5-5",
        serving=_bedrock,
        env={},
    )
    assert (tiers.strong, tiers.cheap) == ("anthropic/claude-opus-5.5", ("anthropic/claude-haiku-5.5",))


def test_the_same_model_under_two_spellings_is_never_both_sides():
    settings = RoutingSettings(
        enabled=True,
        strong_model="bedrock/us.anthropic.claude-haiku-5-5",
        cheap_models=("anthropic/claude-haiku-5.5",),
    )
    tiers = resolve_tiers(
        settings, provider_mode="bedrock", configured_model="anthropic/claude-opus-5.5", serving=_bedrock, env={}
    )
    assert tiers.cheap == ()


def test_operators_own_large_model_stays_the_strong_side():
    tiers = resolve_tiers(
        ON, provider_mode="bedrock", configured_model="anthropic/claude-sonnet-5", serving=_bedrock, env={}
    )
    assert tiers.strong == "anthropic/claude-sonnet-5"
    assert tiers.cheap == ("anthropic/claude-haiku-5.5",)


def test_strong_model_the_provider_cannot_serve_leaves_the_run_unrouted():
    settings = RoutingSettings(enabled=True, strong_model="openai/gpt-5.6-sol")
    tiers = resolve_tiers(
        settings, provider_mode="bedrock", configured_model="anthropic/claude-opus-5.5", serving=_bedrock, env={}
    )
    assert not tiers.available
    assert "openai/gpt-5.6-sol" in tiers.unavailable_reason


def test_cheap_model_the_provider_cannot_serve_is_dropped():
    settings = RoutingSettings(enabled=True, cheap_models=("openai/gpt-5.6-luna", "anthropic/claude-haiku-5.5"))
    tiers = resolve_tiers(
        settings, provider_mode="bedrock", configured_model="anthropic/claude-opus-5.5", serving=_bedrock, env={}
    )
    assert tiers.cheap == ("anthropic/claude-haiku-5.5",)


def test_native_id_is_priced_as_its_canonical_model():
    # Reported on the PR: a native strong id had no price, so the three-to-one
    # rule let Sonnet through as the cheap model for Opus.
    settings = RoutingSettings(
        enabled=True,
        strong_model="bedrock/us.anthropic.claude-opus-5-5",
        cheap_models=("anthropic/claude-sonnet-5", "anthropic/claude-haiku-5.5"),
    )
    tiers = resolve_tiers(
        settings, provider_mode="bedrock", configured_model="anthropic/claude-opus-5.5", serving=_bedrock, env={}
    )
    assert tiers.cheap == ("anthropic/claude-haiku-5.5",)


class _Provider:
    def __init__(self, name, prefixes):
        self.name, self.prefixes = name, prefixes

    def get_native_model_name(self, model):
        return model.split("/", 1)[1]


class _Registry:
    """A Bedrock-forced install that also has an OpenAI key configured."""

    providers = {"bedrock": _Provider("bedrock", ("anthropic", "bedrock")), "openai": _Provider("openai", ("openai",))}

    def resolve_provider_name(self, model, mode):
        prefix = model.split("/", 1)[0]
        forced = self.providers.get(mode)
        if forced and prefix in forced.prefixes:
            return mode
        for name, provider in self.providers.items():
            if prefix in provider.prefixes:
                return name          # the registry's fallback to the model's own provider
        raise RuntimeError("no provider")

    def get_provider(self, name):
        return self.providers.get(name)


def test_forced_provider_does_not_accept_the_registrys_fallback_to_another_provider(monkeypatch):
    import chat.backend.agent.providers as providers
    from chat.backend.agent.routing.tiers import _registry_serving

    monkeypatch.setattr(providers, "get_registry", lambda: _Registry())
    serving = _registry_serving("bedrock")
    assert serving("openai/gpt-5.6-sol") is None
    assert serving("anthropic/claude-haiku-5.5") == "bedrock:claude-haiku-5.5"
    # Without a forced provider the model's own provider is the right one.
    assert _registry_serving("direct")("openai/gpt-5.6-sol") == "openai:gpt-5.6-sol"


def test_vertex_install_stays_on_vertex():
    tiers = resolve_tiers(
        ON, provider_mode="vertex", configured_model="vertex/gemini-4-neon", serving=_same, env={}
    )
    assert tiers.strong.startswith("vertex/")
    assert tiers.cheap
    assert all(m.startswith("vertex/") for m in tiers.cheap)


def test_direct_mode_follows_the_configured_models_provider():
    tiers = resolve_tiers(
        ON, provider_mode="direct", configured_model="openai/gpt-5.6-sol", serving=_same, env={}
    )
    assert tiers.strong == "openai/gpt-5.6-sol"
    assert tiers.cheap == ("openai/gpt-5.6-luna",)


def test_candidate_that_is_not_clearly_cheaper_is_dropped():
    settings = RoutingSettings(
        enabled=True,
        strong_model="anthropic/claude-sonnet-5",
        cheap_models=("anthropic/claude-opus-5.5", "anthropic/claude-haiku-5.5"),
    )
    tiers = resolve_tiers(
        settings, provider_mode="anthropic", configured_model="anthropic/claude-sonnet-5", serving=_same, env={}
    )
    assert tiers.cheap == ("anthropic/claude-haiku-5.5",)


def test_operator_listed_model_with_unknown_price_is_kept():
    settings = RoutingSettings(enabled=True, cheap_models=("thinkingmachines/inkling-2-mini",))
    tiers = resolve_tiers(
        settings, provider_mode="openrouter", configured_model="anthropic/claude-opus-5.5", serving=_same, env={}
    )
    assert tiers.cheap == ("thinkingmachines/inkling-2-mini",)


@pytest.mark.parametrize(
    "mode,model",
    [("ollama", "ollama/qwen2.5"), ("direct", "bedrock/some.gateway-model")],
)
def test_installs_with_nothing_to_route_to_are_left_alone(mode, model):
    tiers = resolve_tiers(ON, provider_mode=mode, configured_model=model, serving=_same, env={})
    assert not tiers.available
    assert tiers.unavailable_reason


def test_org_settings_override_env_defaults_and_bad_values_are_clamped():
    base = settings_from_env({"MODEL_ROUTING": "true", "MODEL_ROUTING_MAX_GATHER_STEPS": "25"})
    merged = apply_overrides(base, {"enabled": False, "auditRate": 7, "cheapModels": ["a/b", " "], "junk": 1})
    assert base.enabled
    assert base.max_gather_steps == 25
    assert merged.enabled is False
    assert merged.audit_rate == 1.0
    assert merged.cheap_models == ("a/b",)
    assert merged.max_gather_steps == 25


def _state(**overrides):
    base = dict(
        is_background=True,
        rca_context={"source": "grafana"},
        incident_id="11111111-1111-1111-1111-111111111111",
        org_id="org-1",
        user_id="u-1",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture
def routing_on(monkeypatch):
    monkeypatch.setattr(planner, "load_settings", lambda org_id: ON)
    monkeypatch.setattr(
        planner, "resolve_tiers", lambda settings, **kw: resolve_tiers(settings, serving=_bedrock, **kw)
    )
    monkeypatch.setattr(planner.store, "incident_features", lambda user_id, incident_id: {})
    monkeypatch.setattr(planner.store, "recent_runs", lambda user_id: [])


def test_alert_investigation_is_routed(routing_on):
    plan, settings = planner.plan_for_state(
        _state(), configured_model="anthropic/claude-opus-5.5", provider_mode="bedrock"
    )
    assert plan.mode is PlanMode.GATHER_THEN_CONCLUDE
    assert (plan.cheap_model, plan.strong_model) == ("anthropic/claude-haiku-5.5", "anthropic/claude-opus-5.5")
    assert plan.baseline_model == "anthropic/claude-opus-5.5"
    assert settings is ON


@pytest.mark.parametrize(
    "overrides",
    [
        {"is_background": False},
        {"rca_context": None},
        {"rca_context": {"source": "slack"}},
        {"rca_context": {"source": "chat"}, "incident_id": None},
        {"rca_context": {"source": "monitor_request"}},
        {"rca_context": {"source": "auto_monitors"}},
        {"is_pr_review": True},
        {"is_postmortem_action": True},
    ],
)
def test_conversations_and_one_off_actions_keep_their_model(routing_on, overrides):
    plan, _ = planner.plan_for_state(
        _state(**overrides), configured_model="anthropic/claude-opus-5.5", provider_mode="bedrock"
    )
    assert plan is None


def test_rca_triggered_by_hand_on_an_incident_is_routed(routing_on):
    plan, _ = planner.plan_for_state(
        _state(rca_context={"source": "chat"}), configured_model="anthropic/claude-opus-5.5", provider_mode="bedrock"
    )
    assert plan is not None
    assert plan.routed


def test_routing_is_off_unless_enabled(monkeypatch):
    monkeypatch.setattr(planner, "load_settings", lambda org_id: RoutingSettings())
    plan, _ = planner.plan_for_state(
        _state(), configured_model="anthropic/claude-opus-5.5", provider_mode="bedrock"
    )
    assert plan is None
