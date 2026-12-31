"""Bedrock inference-profile id derivation (geo prefix + region resolution).

Covers the two gaps flagged in review on #666:
 - Fable 5 / 5.1 have no ``eu.`` or ``apac.`` profile, so deriving one 404s.
 - ``BEDROCK_REGION=global`` was special-cased in pricing but unreachable in the
   provider, because ``global`` is not an AWS region boto3 can sign against.
"""
import importlib.util
import os
import sys
import types

import pytest

_SERVER_DIR = os.path.join(os.path.dirname(__file__), os.pardir, os.pardir)
_PROVIDER_PATH = os.path.join(
    _SERVER_DIR, "chat", "backend", "agent", "providers", "bedrock_provider.py"
)


@pytest.fixture()
def bedrock_module(monkeypatch):
    """Load bedrock_provider with the langchain/relative-import surface stubbed.

    Loaded by path (not imported as a package) so the test does not drag in the whole
    providers package — the module only needs ModelMapper and a ChatOpenAI symbol.
    """
    from chat.backend.agent.model_mapper import ModelMapper

    langchain_openai = types.ModuleType("langchain_openai")
    langchain_openai.ChatOpenAI = type("ChatOpenAI", (), {})
    monkeypatch.setitem(sys.modules, "langchain_openai", langchain_openai)

    pkg_name = "_bedrock_pkg_under_test"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = []
    monkeypatch.setitem(sys.modules, pkg_name, pkg)

    # Relative imports (`.base_provider`, `._sampling_guard`, `..model_mapper`).
    base_provider = types.ModuleType(f"{pkg_name}.base_provider")
    base_provider.BaseLLMProvider = type("BaseLLMProvider", (), {"__init__": lambda self: None})
    monkeypatch.setitem(sys.modules, f"{pkg_name}.base_provider", base_provider)

    sampling_guard = types.ModuleType(f"{pkg_name}._sampling_guard")
    sampling_guard.make_adaptive_sampling_cls = lambda cls, **kw: cls
    monkeypatch.setitem(sys.modules, f"{pkg_name}._sampling_guard", sampling_guard)

    mapper_mod = types.ModuleType("_bedrock_parent_model_mapper")
    mapper_mod.ModelMapper = ModelMapper
    monkeypatch.setitem(sys.modules, "_bedrock_parent_model_mapper", mapper_mod)

    with open(_PROVIDER_PATH, encoding="utf-8") as f:
        source = f.read()
    source = source.replace("from ..model_mapper import", "from _bedrock_parent_model_mapper import")

    spec = importlib.util.spec_from_loader(f"{pkg_name}.bedrock_provider", loader=None)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = pkg_name
    monkeypatch.setitem(sys.modules, f"{pkg_name}.bedrock_provider", module)
    exec(compile(source, _PROVIDER_PATH, "exec"), module.__dict__)
    return module


def _provider(bedrock_module, region):
    provider = bedrock_module.BedrockProvider.__new__(bedrock_module.BedrockProvider)
    provider.base_url = None
    provider.region = region
    return provider


class TestGeoPrefix:
    @pytest.mark.parametrize(
        ("region", "expected"),
        [
            ("us-east-1", "us"),
            ("eu-west-1", "eu"),
            ("ap-southeast-2", "apac"),
            ("", "us"),
            (None, "us"),
            # `global` selects Bedrock's global profiles, which bill at the direct rate.
            ("global", "global"),
            ("GLOBAL", "global"),
        ],
    )
    def test_geo_prefix_for_region(self, bedrock_module, region, expected):
        assert bedrock_module._geo_prefix_for(region) == expected


class TestClientRegionResolution:
    """`global` is a profile geo, not an AWS endpoint — boto3 needs a real region."""

    def test_real_region_passes_through(self, bedrock_module):
        assert bedrock_module._resolve_client_region("eu-west-1") == "eu-west-1"

    def test_global_falls_back_to_aws_region(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("AWS_REGION", "eu-central-1")
        assert bedrock_module._resolve_client_region("global") == "eu-central-1"

    def test_global_falls_back_to_aws_default_region(self, bedrock_module, monkeypatch):
        monkeypatch.delenv("AWS_REGION", raising=False)
        monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
        assert bedrock_module._resolve_client_region("global") == "ap-south-1"

    def test_global_falls_back_to_us_east_1(self, bedrock_module, monkeypatch):
        monkeypatch.delenv("AWS_REGION", raising=False)
        monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
        assert bedrock_module._resolve_client_region("global") == "us-east-1"

    def test_global_never_returned_as_a_client_region(self, bedrock_module, monkeypatch):
        """Even if the AWS vars also say `global`, boto3 must not receive it."""
        monkeypatch.setenv("AWS_REGION", "global")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "global")
        assert bedrock_module._resolve_client_region("global") == "us-east-1"


class TestInferenceProfileIds:
    def test_us_region_derives_us_profile(self, bedrock_module):
        provider = _provider(bedrock_module, "us-east-1")
        assert provider.get_native_model_name("anthropic/claude-opus-5.5") == (
            "us.anthropic.claude-opus-5-5"
        )

    def test_eu_region_derives_eu_profile_for_normal_models(self, bedrock_module):
        provider = _provider(bedrock_module, "eu-west-1")
        assert provider.get_native_model_name("anthropic/claude-opus-5.5") == (
            "eu.anthropic.claude-opus-5-5"
        )

    @pytest.mark.parametrize("model", ["anthropic/claude-fable-5.1", "anthropic/claude-fable-5"])
    @pytest.mark.parametrize("region", ["eu-west-1", "ap-southeast-2"])
    def test_fable_uses_global_profile_outside_us(self, bedrock_module, model, region):
        """AWS publishes Fable only as us./global. — an eu./apac. id would 404."""
        provider = _provider(bedrock_module, region)
        native = provider.get_native_model_name(model)
        assert native.startswith("global."), native

    @pytest.mark.parametrize("model", ["anthropic/claude-fable-5.1", "anthropic/claude-fable-5"])
    def test_fable_still_uses_us_profile_in_us(self, bedrock_module, model):
        provider = _provider(bedrock_module, "us-east-1")
        assert provider.get_native_model_name(model).startswith("us.")

    def test_global_region_derives_global_profile(self, bedrock_module):
        provider = _provider(bedrock_module, "global")
        assert provider.get_native_model_name("anthropic/claude-opus-5.5") == (
            "global.anthropic.claude-opus-5-5"
        )

    def test_dated_models_keep_their_version_suffix(self, bedrock_module):
        provider = _provider(bedrock_module, "us-east-1")
        assert provider.get_native_model_name("anthropic/claude-sonnet-4.5") == (
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
        )
        assert provider.get_native_model_name("anthropic/claude-haiku-4.5") == (
            "us.anthropic.claude-haiku-4-5-20251001-v1:0"
        )

    def test_haiku_55_has_no_date_suffix(self, bedrock_module):
        provider = _provider(bedrock_module, "us-east-1")
        assert provider.get_native_model_name("anthropic/claude-haiku-5.5") == (
            "us.anthropic.claude-haiku-5-5"
        )

    def test_explicit_bedrock_id_passes_through(self, bedrock_module):
        provider = _provider(bedrock_module, "eu-west-1")
        assert provider.get_native_model_name("bedrock/global.anthropic.claude-fable-5-1") == (
            "global.anthropic.claude-fable-5-1"
        )

    def test_non_anthropic_model_passes_through(self, bedrock_module):
        provider = _provider(bedrock_module, "us-east-1")
        assert provider.get_native_model_name("meta/llama-3") == "meta/llama-3"


class TestOutputLimit:
    """Native mode sends an explicit output-token limit: without one, Bedrock Converse
    stops every reply at 4096 output tokens whatever the model can do."""

    @staticmethod
    def _built_config(bedrock_module, monkeypatch, **kwargs):
        captured = {}

        class _Recorder:
            def __init__(self, **config):
                captured.update(config)

        monkeypatch.setattr(bedrock_module, "_adaptive_bedrock_converse", lambda: _Recorder)
        provider = _provider(bedrock_module, "us-west-2")
        provider.access_key = provider.secret_key = provider.session_token = provider.profile = None
        provider.get_chat_model("anthropic/claude-haiku-5.5", **kwargs)
        return captured

    def test_default_limit_is_sent(self, bedrock_module, monkeypatch):
        monkeypatch.delenv("BEDROCK_MAX_OUTPUT_TOKENS", raising=False)
        assert self._built_config(bedrock_module, monkeypatch)["max_tokens"] == 32000

    def test_env_overrides_the_default(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("BEDROCK_MAX_OUTPUT_TOKENS", "8000")
        assert self._built_config(bedrock_module, monkeypatch)["max_tokens"] == 8000

    def test_zero_sends_no_limit(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("BEDROCK_MAX_OUTPUT_TOKENS", "0")
        assert "max_tokens" not in self._built_config(bedrock_module, monkeypatch)

    def test_non_numeric_env_falls_back_to_the_default(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("BEDROCK_MAX_OUTPUT_TOKENS", "lots")
        assert self._built_config(bedrock_module, monkeypatch)["max_tokens"] == 32000

    def test_callers_own_limit_wins(self, bedrock_module, monkeypatch):
        monkeypatch.delenv("BEDROCK_MAX_OUTPUT_TOKENS", raising=False)
        assert self._built_config(bedrock_module, monkeypatch, max_tokens=1234)["max_tokens"] == 1234


class TestModelEffort:
    """BEDROCK_MODEL_EFFORT reaches the agent's own calls to that model, and nothing else."""

    HAIKU = "anthropic/claude-haiku-5.5"

    @pytest.fixture(autouse=True)
    def _no_limit_env(self, monkeypatch):
        monkeypatch.delenv("BEDROCK_MAX_OUTPUT_TOKENS", raising=False)
        monkeypatch.delenv("BEDROCK_MODEL_EFFORT", raising=False)

    def _config(self, bedrock_module, monkeypatch, model=HAIKU, **kwargs):
        captured = {}
        monkeypatch.setattr(
            bedrock_module, "_adaptive_bedrock_converse", lambda: lambda **cfg: captured.update(cfg)
        )
        provider = _provider(bedrock_module, "us-west-2")
        provider.access_key = provider.secret_key = provider.session_token = provider.profile = None
        provider.get_chat_model(model, **kwargs)
        assert "use_model_effort" not in captured
        return captured

    def test_unset_changes_nothing(self, bedrock_module, monkeypatch):
        config = self._config(bedrock_module, monkeypatch, use_model_effort=True)
        assert "additional_model_request_fields" not in config
        assert config["max_tokens"] == 32000

    def test_max_is_sent_with_room_to_answer(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("BEDROCK_MODEL_EFFORT", "anthropic/claude-haiku-5.5=max")
        config = self._config(bedrock_module, monkeypatch, use_model_effort=True)
        assert config["additional_model_request_fields"] == {"output_config": {"effort": "max"}}
        assert config["max_tokens"] == 64000

    def test_a_set_output_limit_wins(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("BEDROCK_MODEL_EFFORT", "anthropic/claude-haiku-5.5=max")
        monkeypatch.setenv("BEDROCK_MAX_OUTPUT_TOKENS", "20000")
        assert self._config(bedrock_module, monkeypatch, use_model_effort=True)["max_tokens"] == 20000

    def test_lower_levels_keep_the_default_limit(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("BEDROCK_MODEL_EFFORT", "anthropic/claude-haiku-5.5=high")
        assert self._config(bedrock_module, monkeypatch, use_model_effort=True)["max_tokens"] == 32000

    def test_helper_calls_are_left_alone(self, bedrock_module, monkeypatch):
        # Thinking turned off returns a 400 at max, so these must never get the effort.
        monkeypatch.setenv("BEDROCK_MODEL_EFFORT", "anthropic/claude-haiku-5.5=max")
        off = {"thinking": {"type": "disabled"}}
        config = self._config(bedrock_module, monkeypatch, additional_model_request_fields=off)
        assert config["additional_model_request_fields"] == off
        assert config["max_tokens"] == 32000

    @pytest.mark.parametrize("model", ["anthropic/claude-haiku-4.5", "anthropic/claude-opus-5.5"])
    def test_other_models_are_left_alone(self, bedrock_module, monkeypatch, model):
        monkeypatch.setenv("BEDROCK_MODEL_EFFORT", "anthropic/claude-haiku-5.5=max")
        config = self._config(bedrock_module, monkeypatch, model=model, use_model_effort=True)
        assert "additional_model_request_fields" not in config

    def test_other_request_fields_are_kept(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("BEDROCK_MODEL_EFFORT", "anthropic/claude-haiku-5.5=xhigh")
        config = self._config(
            bedrock_module, monkeypatch, use_model_effort=True,
            additional_model_request_fields={"output_config": {"other": 1}, "x": 2},
        )
        assert config["additional_model_request_fields"] == {
            "output_config": {"other": 1, "effort": "xhigh"}, "x": 2,
        }

    @pytest.mark.parametrize(
        ("value", "model", "expected"),
        [
            ("anthropic/claude-haiku-5.5=max", "bedrock/us.anthropic.claude-haiku-5-5", "max"),
            ("claude-haiku-5-5 = MAX , anthropic/claude-opus-5.5=high", HAIKU, "max"),
            ("claude-haiku-5-5=max,anthropic/claude-opus-5.5=high", "anthropic/claude-opus-5.5", "high"),
            ("anthropic/claude-haiku-5.5=most", HAIKU, None),
            ("max", HAIKU, None),
            ("=max", HAIKU, None),
            (",,", HAIKU, None),
        ],
    )
    def test_parsing(self, bedrock_module, monkeypatch, value, model, expected):
        monkeypatch.setenv("BEDROCK_MODEL_EFFORT", value)
        assert bedrock_module.model_effort(model) == expected

    def test_gateway_mode_never_sees_it(self, bedrock_module, monkeypatch):
        monkeypatch.setenv("BEDROCK_MODEL_EFFORT", "anthropic/claude-haiku-5.5=max")
        captured = {}
        monkeypatch.setattr(bedrock_module, "ChatOpenAI", lambda **cfg: captured.update(cfg))
        provider = _provider(bedrock_module, "us-west-2")
        provider.base_url, provider.api_key = "https://gateway.example/v1", "k"
        provider.get_chat_model(self.HAIKU, use_model_effort=True)
        assert captured and "use_model_effort" not in captured
        assert "additional_model_request_fields" not in captured
