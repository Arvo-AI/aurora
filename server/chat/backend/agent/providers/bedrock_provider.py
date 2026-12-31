"""
AWS Bedrock provider implementation.

One provider, two modes, auto-selected from configuration:

1. Gateway mode (OpenAI-compatible) — when ``BEDROCK_BASE_URL`` is set, Aurora
   sends OpenAI-shaped requests (``POST .../v1/chat/completions``) to that URL via
   ``ChatOpenAI``. This is the customer's case: a Bedrock endpoint inside their VPC
   (ALB + Lambda) that exposes an OpenAI-compatible API, typically with no API key
   (the VPC boundary handles auth). Reuses the same plumbing as OpenRouter.

2. Native mode (AWS SDK) — when no base URL is set, Aurora talks to AWS Bedrock
   directly via ``langchain_aws.ChatBedrockConverse`` using region + AWS
   credentials (or an IAM role via boto3's default chain). On-demand Claude on
   Bedrock requires an inference-profile id (e.g. ``us.anthropic.claude-...``),
   not the bare model id.

Set ``BEDROCK_REGION=global`` to route through Bedrock's ``global.`` inference
profiles, which bill at the direct list price instead of the ~10% cross-region
premium. ``global`` names a profile geo rather than an AWS endpoint, so boto3 is
still signed against a real region (``AWS_REGION`` / ``AWS_DEFAULT_REGION``,
defaulting to us-east-1).

Native mode sends an explicit output-token limit (``BEDROCK_MAX_OUTPUT_TOKENS``,
default 32000). Without one, Bedrock Converse stops every reply at 4096 output tokens
whatever the model can do, and thinking counts toward that — so a long reasoning step
or a long report was cut off mid-way.

``BEDROCK_MODEL_EFFORT`` (native mode, empty by default) sets how hard a model thinks when
it does the agent's own work, e.g. ``anthropic/claude-haiku-5.5=max``.

Configuration is environment-variable based, like Ollama and Vertex. Bedrock-
specific ``BEDROCK_*`` vars take precedence over the standard ``AWS_*`` vars.
"""

import functools
import logging
import os

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI

from chat.backend.agent.utils.cache_control import (
    CACHE_STYLE_CACHE_CONTROL,
    CACHE_STYLE_BEDROCK,
)

from .base_provider import BaseLLMProvider
from ._sampling_guard import make_adaptive_sampling_cls
from ..model_mapper import ModelMapper

logger = logging.getLogger(__name__)

# Legacy Claude generations Bedrock has no prompt caching for; a cachePoint would 400.
# 3.5 Sonnet v2 does cache, so only the v1 id is listed. A rejection is retried by the cache guard.
_NO_CACHE_CLAUDE = (
    "claude-v2",
    "claude-instant",
    "claude-3-haiku",
    "claude-3-sonnet",
    "claude-3-opus",
    "claude-3-5-sonnet-20240620-v1",
)

# Anthropic native model name (dashed) -> Bedrock inference-profile base (without the
# region/geo prefix). Only models whose Bedrock id carries a version/date suffix that
# can't be derived from the name are listed here; bare models (e.g. claude-opus-5-5,
# claude-sonnet-5, claude-haiku-5-5) derive `anthropic.<name>` automatically. The geo prefix (us./eu./apac.)
# is prepended at runtime from the configured region, so this stays region-agnostic.
_ANTHROPIC_TO_BEDROCK_BASE = {
    "claude-opus-4-6": "anthropic.claude-opus-4-6-v1",
    "claude-opus-4-5": "anthropic.claude-opus-4-5-20251101-v1:0",
    "claude-sonnet-4-5": "anthropic.claude-sonnet-4-5-20250929-v1:0",
    "claude-haiku-4-5": "anthropic.claude-haiku-4-5-20251001-v1:0",
}

# Models AWS publishes only as `us.` and `global.` inference profiles — no `eu.` or
# `apac.` variant exists. Deriving one from the region would yield a 404 on an EU/APAC
# install, so those geos route to the `global.` profile, which is listed in every region.
_GLOBAL_ONLY_GEO_MODELS = {
    "claude-fable-5-1",
    "claude-fable-5",
}

# `BEDROCK_REGION=global` selects Bedrock's global inference profiles (billed at the
# direct rate, no cross-region premium). It names a profile geo, not an AWS endpoint.
_GLOBAL_GEO = "global"
# boto3 still has to sign against a real region when the global profile is in use.
_GLOBAL_HOME_REGION_FALLBACK = "us-east-1"


def _geo_prefix_for(region: str) -> str:
    """Bedrock cross-region inference-profile geo prefix derived from the AWS region."""
    r = (region or "us-east-1").lower()
    # Opt-in global routing — `global.` profiles bill at the direct list price.
    if r == _GLOBAL_GEO:
        return _GLOBAL_GEO
    if r.startswith("eu"):
        return "eu"
    if r.startswith("ap"):
        return "apac"
    return "us"


def _resolve_client_region(region: str | None) -> str | None:
    """Real AWS region for boto3, given a possibly-``global`` profile geo.

    ``global`` is not an AWS region: passing it to boto3 produces an unresolvable
    endpoint. Fall back to the standard AWS region vars, then to us-east-1, so
    ``BEDROCK_REGION=global`` is actually a configuration the provider supports —
    and so pricing (which treats ``global`` as premium-free) matches routing.
    """
    if (region or "").lower() != _GLOBAL_GEO:
        return region
    for candidate in (os.getenv("AWS_REGION"), os.getenv("AWS_DEFAULT_REGION")):
        if candidate and candidate.lower() != _GLOBAL_GEO:
            return candidate
    return _GLOBAL_HOME_REGION_FALLBACK


# Output-token limit sent on native Converse calls when the caller sets none. Bedrock's
# own default is 4096. A model with a lower ceiling rejects this by naming its ceiling,
# and the adaptive subclass clamps to it (see _sampling_guard).
_DEFAULT_MAX_OUTPUT_TOKENS = 32000


# Thinking counts toward the limit, and at these levels a long think can use all of the
# default and leave no room for the answer.
_DEEP_EFFORT_MAX_OUTPUT_TOKENS = 64000
_DEEP_EFFORTS = ("xhigh", "max")
_EFFORT_LEVELS = ("low", "medium", "high", *_DEEP_EFFORTS)


def _model_key(model: str) -> str:
    """``anthropic/claude-haiku-5.5`` and ``bedrock/us.anthropic.claude-haiku-5-5``
    both become ``claude-haiku-5-5``."""
    name = model.strip().lower().split("/", 1)[-1].replace(".", "-")
    return name[max(name.find("claude"), 0):]


def model_effort(model: str) -> str | None:
    """Effort that ``BEDROCK_MODEL_EFFORT`` sets for ``model``, or None to send none.

    The value is a comma-separated list of ``model=level``. It is per model because a
    model without effort (Haiku 4.5) rejects the call. An entry that can't be read is
    skipped with a warning, never fatal.
    """
    found = None
    for entry in (os.getenv("BEDROCK_MODEL_EFFORT") or "").split(","):
        if not entry.strip():
            continue
        name, _, level = entry.partition("=")
        level = level.strip().lower()
        if not name.strip() or level not in _EFFORT_LEVELS:
            logger.warning(
                "Ignoring an entry of BEDROCK_MODEL_EFFORT; expected model=level, level one of %s.",
                ", ".join(_EFFORT_LEVELS),
            )
            continue
        if _model_key(name) == _model_key(model):
            found = level
    return found


def _max_output_tokens(effort: str | None = None) -> int | None:
    """Output-token limit for native Converse calls. ``BEDROCK_MAX_OUTPUT_TOKENS``
    overrides the default; ``0`` sends no limit, so Bedrock's own default applies."""
    raw = (os.getenv("BEDROCK_MAX_OUTPUT_TOKENS") or "").strip()
    if not raw:
        return _DEEP_EFFORT_MAX_OUTPUT_TOKENS if effort in _DEEP_EFFORTS else _DEFAULT_MAX_OUTPUT_TOKENS
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "Ignoring non-numeric BEDROCK_MAX_OUTPUT_TOKENS; using %s.",
            _DEFAULT_MAX_OUTPUT_TOKENS,
        )
        return _DEFAULT_MAX_OUTPUT_TOKENS
    return value if value > 0 else None


@functools.lru_cache(maxsize=1)  # the guards below cache per base class: build it once
def _adaptive_bedrock_converse():
    """Lazily import ``ChatBedrockConverse`` (so gateway-only deployments don't need
    langchain-aws) and wrap it with the shared self-heal (rejected sampling params, and
    an output limit above the model's ceiling). ``wrap_async=False``:
    Converse's async path dispatches to the sync one via ``BaseChatModel``, so wrapping
    async too would retry twice. ``ImportError`` propagates to the caller (kept as a
    friendly RuntimeError there)."""
    from botocore.exceptions import EventStreamError
    from langchain_aws import ChatBedrockConverse
    from langchain_core.language_models.chat_models import generate_from_stream

    from ._bedrock_cache_guard import make_bedrock_cache_safe_cls

    class _StreamReadConverse(ChatBedrockConverse):
        """Reads a non-streaming reply as a stream. Plain Converse sends nothing until
        the reply is complete, so a long one hit the read timeout and was generated again
        from zero. As a stream, the timeout limits silence, not the whole reply."""

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            # This model or call cannot stream. The library's check misses the flag
            # that bind_tools() sets on a call for system tools.
            if kwargs.get("disable_streaming") is True or self._streaming_disabled(**kwargs):
                return super()._generate(messages, stop, run_manager, **kwargs)
            for last_try in (False, True):
                try:
                    # No run_manager: it would report an internal call's tokens as chat output.
                    return generate_from_stream(super()._stream(messages, stop, **kwargs))
                except (EventStreamError, ConnectionError):
                    # Bedrock failed after the reply started, where botocore no longer retries.
                    if last_try:
                        raise

    # Cache guard outermost: it strips markers, the sampling guard strips sampling params
    return make_bedrock_cache_safe_cls(
        make_adaptive_sampling_cls(
            _StreamReadConverse, wrap_async=False, heal_output_limit=True
        )
    )


class BedrockProvider(BaseLLMProvider):
    """AWS Bedrock provider with OpenAI-compatible gateway and native SDK modes."""

    def __init__(self):
        super().__init__()
        # Gateway mode (OpenAI-compatible URL fronting Bedrock). Presence of this
        # URL auto-selects gateway mode.
        self.base_url = os.getenv("BEDROCK_BASE_URL")
        # Gateway auth is typically unnecessary (VPC boundary handles it); ChatOpenAI
        # still requires a non-empty key, so fall back to a placeholder.
        self.api_key = os.getenv("BEDROCK_API_KEY") or "not-needed"

        # Native mode (AWS SDK). BEDROCK_* takes precedence over standard AWS_*.
        self.region = (
            os.getenv("BEDROCK_REGION")
            or os.getenv("AWS_REGION")
            or os.getenv("AWS_DEFAULT_REGION")
        )
        self.access_key = os.getenv("BEDROCK_ACCESS_KEY_ID") or os.getenv("AWS_ACCESS_KEY_ID")
        self.secret_key = os.getenv("BEDROCK_SECRET_ACCESS_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY")
        self.session_token = os.getenv("BEDROCK_SESSION_TOKEN") or os.getenv("AWS_SESSION_TOKEN")
        self.profile = os.getenv("BEDROCK_PROFILE")

    def get_chat_model(
        self, model: str, temperature: float = 0.4, **kwargs
    ) -> BaseChatModel:
        if not self.is_available():
            raise RuntimeError(
                "Bedrock provider is not available. Set BEDROCK_BASE_URL (gateway mode) "
                "or BEDROCK_REGION/AWS_REGION (native mode)."
            )

        if not self.supports_model(model):
            raise ValueError(f"Model {model} is not supported by Bedrock provider")

        native_model = self.get_native_model_name(model)
        # Only a caller that asks for it gets the configured effort: short helper calls
        # turn thinking off or have a small output limit, and both fail at a high effort.
        effort = model_effort(model) if kwargs.pop("use_model_effort", False) else None

        # Gateway mode is auto-selected by the presence of BEDROCK_BASE_URL; otherwise
        # native mode (AWS SDK). is_available() above guarantees one of the two is set.
        if self.base_url:
            # Gateway ChatOpenAI has no Converse field. Drop it so the call still builds.
            kwargs.pop("additional_model_request_fields", None)
            logger.info(f"Creating Bedrock (gateway) chat model: {native_model} (base_url={self.base_url})")
            config = {
                "model": native_model,
                "temperature": temperature,
                "openai_api_base": self.base_url,
                "openai_api_key": self.api_key,
                "request_timeout": 120.0,
                "max_retries": 3,
                "stream_usage": True,
            }
            config.update(kwargs)
            # Self-heal sampling params in case the gateway forwards temperature/top_p to a
            # model that rejects them (e.g. Opus 4.7+) instead of dropping them itself.
            # ChatOpenAI has native async paths, so wrap them too (wrap_async default).
            return make_adaptive_sampling_cls(ChatOpenAI)(**config)

        # Native mode — AWS SDK via langchain_aws. Imported lazily so gateway-only
        # deployments don't require langchain-aws to be installed. The adaptive subclass
        # auto-drops sampling params a model rejects (e.g. Opus 4.7+ remove temperature)
        # without a hardcoded per-model list.
        try:
            converse_cls = _adaptive_bedrock_converse()
        except ImportError as e:
            raise RuntimeError(
                "Bedrock native mode requires the 'langchain-aws' package. Install it "
                "(pip install langchain-aws) or use gateway mode by setting BEDROCK_BASE_URL."
            ) from e

        # ChatBedrockConverse forbids extra fields. `streaming` isn't one, and
        # `request_timeout` is the OpenAI spelling — passed through, it used to land
        # in the Converse body and 400. Streaming still works via .astream().
        kwargs.pop("streaming", None)
        kwargs.pop("request_timeout", None)

        logger.info(f"Creating Bedrock (native) chat model: {native_model} (region={self.region})")
        config = {
            "model": native_model,
            "temperature": temperature,
            # `global` is a profile geo, not an AWS region — boto3 needs a real one to sign against.
            "region_name": _resolve_client_region(self.region),
            # Longest silence allowed. Bedrock sends nothing while Claude thinks, and a full
            # output limit of thinking takes over 120 s on Haiku 5.5 and about 300 s at the
            # speed of Sonnet 5 or Opus 5.5.
            "timeout": 600,
            # botocore counts this as retries: the first call plus three. It does not retry
            # once the reply has started, so a long silence after that ends the call.
            "max_retries": 3,
        }
        # Without maxTokens, Converse cuts every reply at 4096 output tokens. A caller's
        # own max_tokens (in kwargs, applied below) still wins.
        output_limit = _max_output_tokens(effort)
        if output_limit is not None:
            config["max_tokens"] = output_limit
        # Pass explicit credentials only if set; otherwise rely on boto3's default
        # chain (env / shared config / IAM role).
        if self.access_key and self.secret_key:
            config["aws_access_key_id"] = self.access_key
            config["aws_secret_access_key"] = self.secret_key
            if self.session_token:
                config["aws_session_token"] = self.session_token
        if self.profile:
            config["credentials_profile_name"] = self.profile

        config.update(kwargs)
        if effort:
            fields = config.get("additional_model_request_fields") or {}
            config["additional_model_request_fields"] = {
                **fields,
                "output_config": {**(fields.get("output_config") or {}), "effort": effort},
            }
            logger.info("Bedrock effort for %s: %s", native_model, effort)
        return converse_cls(**config)

    def is_available(self) -> bool:
        """Available when a gateway URL is set or a native region is resolvable."""
        return bool(self.base_url) or bool(self.region)

    def prompt_cache_style(self, model: str) -> str | None:
        # Gateway: marker passes through ChatOpenAI untouched; whether the gateway
        # honors it is up to its translation layer, so keep the pre-existing behavior.
        if self.base_url:
            if model.split("/", 1)[0].lower() == "anthropic":
                return CACHE_STYLE_CACHE_CONTROL
            return None

        # Native Converse: only Claude models that Bedrock lets you cache
        native = self.get_native_model_name(model).lower()
        if "anthropic.claude" not in native or any(p in native for p in _NO_CACHE_CLAUDE):
            return None
        return CACHE_STYLE_BEDROCK

    def supports_model(self, model: str) -> bool:
        """Bedrock serves explicit ``bedrock/`` ids and Anthropic Claude models (so a
        clean ``anthropic/claude-*`` pick routes here under LLM_PROVIDER_MODE=bedrock).
        Anything else (OpenAI/Google/Gemini, or another prefix like ``openrouter/``)
        falls back to its own provider — match by prefix, not a loose substring."""
        prefix = model.split("/", 1)[0] if "/" in model else ""
        if prefix in ("bedrock", "anthropic"):
            return True
        # Bare canonical Claude name with no provider prefix, e.g. "claude-sonnet-4-6".
        return prefix == "" and model.lower().startswith("claude")

    def get_native_model_name(self, model: str) -> str:
        # Explicit bedrock id -> use the suffix as-is.
        if "/" in model and model.split("/", 1)[0] == "bedrock":
            return model.split("/", 1)[1]
        # Clean Anthropic id -> Bedrock inference-profile id. Runs in both native and gateway
        # mode: a Bedrock-fronting gateway still expects profile ids, not clean names. Geo
        # prefix defaults to "us" (override with BEDROCK_REGION for eu/apac).
        anth = ModelMapper.get_native_name(model, "anthropic")
        key = anth.replace(".", "-").lower()
        if key.startswith("claude"):
            base = _ANTHROPIC_TO_BEDROCK_BASE.get(key, f"anthropic.{key}")
            geo = _geo_prefix_for(self.region)
            # No eu./apac. profile exists for these — use the globally-listed one instead
            # of deriving an id AWS would 404 on.
            if geo not in ("us", _GLOBAL_GEO) and key in _GLOBAL_ONLY_GEO_MODELS:
                logger.info(
                    "Bedrock has no '%s.' inference profile for %s; using the 'global.' profile.",
                    geo, key,
                )
                geo = _GLOBAL_GEO
            return f"{geo}.{base}"
        # Not a recognized Anthropic model — pass through (Bedrock will surface a clear error).
        return model

    def get_supported_models(self) -> list[str]:
        return []
