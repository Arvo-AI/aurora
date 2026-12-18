import logging
import os
import re
import time
from typing import Dict, Optional, Any
from dataclasses import dataclass
import tiktoken
import json
from utils.db.connection_pool import db_pool
from utils.auth.stateless_auth import set_rls_context
from .openrouter_pricing_service import get_pricing_service
from .provider_pricing_service import get_provider_pricing_service
from chat.backend.agent.bedrock_sonnet import SONNET_55_PICK, SONNET_55_PROFILE_GEOS, is_bedrock_sonnet_55
from chat.backend.agent.ergo import (
    ERGO_GLOBAL_PROFILE, ERGO_OPENROUTER_ID, ERGO_PROFILES, ERGO_US_PROFILE, ergo_catalog_id,
)
from .cache_control import claude_family
from .usage_normalizer import normalize_usage

logger = logging.getLogger(__name__)


@dataclass
class LLMUsage:
    """Data class for LLM usage tracking"""

    user_id: str
    session_id: Optional[str]
    model_name: str
    api_provider: str
    request_type: str
    input_tokens: int
    output_tokens: int
    estimated_cost: float
    response_time_ms: int
    org_id: Optional[str] = None
    error_message: Optional[str] = None
    request_metadata: Optional[Dict[str, Any]] = None
    # Subsets of input_tokens served from / written to the provider prompt cache
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class LLMUsageTracker:
    """Tracks LLM usage including token counting and cost calculation"""

    MODEL_PRICING = {
        # Ergo: USD per 1K tokens, with the Bedrock profile's own rates already included.
        ERGO_OPENROUTER_ID: {"input": 0.001, "output": 0.003, "cached_input": 0.00003},
        f"bedrock/{ERGO_GLOBAL_PROFILE}": {
            "input": 0.001, "output": 0.003, "cached_input": 0.00003, "cache_write": 0.00125,
        },
        f"bedrock/{ERGO_US_PROFILE}": {
            "input": 0.0011, "output": 0.0033, "cached_input": 0.000033, "cache_write": 0.001375,
        },
        # OpenAI (direct API pricing per 1K tokens)
        # cached_input = automatic prompt caching discount
        "openai/gpt-6-astra": {"input": 0.010, "output": 0.050, "cached_input": 0.001},
        "openai/gpt-5.6-sol": {"input": 0.004, "output": 0.020, "cached_input": 0.0004},
        "openai/gpt-5.6-terra": {"input": 0.002, "output": 0.012, "cached_input": 0.0002},
        "openai/gpt-5.6-luna": {"input": 0.0002, "output": 0.0012, "cached_input": 0.00002},
        "openai/gpt-5.5": {"input": 0.005, "output": 0.030, "cached_input": 0.00125},
        "openai/gpt-5.4": {"input": 0.0025, "output": 0.015, "cached_input": 0.000625},
        "openai/gpt-5.2": {"input": 0.00175, "output": 0.014, "cached_input": 0.0004375},
        "openai/o3": {"input": 0.002, "output": 0.008, "cached_input": 0.0005},
        "openai/o3-mini": {"input": 0.0011, "output": 0.0044, "cached_input": 0.000275},
        "openai/o4-mini": {"input": 0.0011, "output": 0.0044, "cached_input": 0.000275},
        "openai/gpt-4.1": {"input": 0.002, "output": 0.008, "cached_input": 0.0005},
        "openai/gpt-4.1-mini": {"input": 0.0004, "output": 0.0016, "cached_input": 0.0001},
        "openai/gpt-4o": {"input": 0.0025, "output": 0.01, "cached_input": 0.00125},
        "openai/gpt-4o-mini": {"input": 0.00015, "output": 0.0006, "cached_input": 0.000075},
        # Anthropic (cached input = 90% discount)
        "anthropic/claude-opus-5.5": {"input": 0.004, "output": 0.020, "cached_input": 0.0002},
        "anthropic/claude-opus-5-5": {"input": 0.004, "output": 0.020, "cached_input": 0.0002},
        "anthropic/claude-sonnet-5.5": {"input": 0.002, "output": 0.010, "cached_input": 0.0001},
        "anthropic/claude-sonnet-5": {"input": 0.002, "output": 0.010, "cached_input": 0.0002},
        # Haiku 5.5 base tier (prompts up to 100K tokens). Above that Anthropic bills 5x.
        "anthropic/claude-haiku-5.5": {"input": 0.0001, "output": 0.0005, "cached_input": 0.00001},
        "anthropic/claude-haiku-5-5": {"input": 0.0001, "output": 0.0005, "cached_input": 0.00001},
        "anthropic/claude-fable-5.1": {"input": 0.010, "output": 0.050, "cached_input": 0.00025},
        "anthropic/claude-fable-5-1": {"input": 0.010, "output": 0.050, "cached_input": 0.00025},
        "anthropic/claude-fable-5": {"input": 0.010, "output": 0.050, "cached_input": 0.001},
        "anthropic/claude-opus-4.7": {"input": 0.005, "output": 0.025, "cached_input": 0.0005},
        "anthropic/claude-opus-4-7": {"input": 0.005, "output": 0.025, "cached_input": 0.0005},
        "anthropic/claude-opus-4.6": {"input": 0.005, "output": 0.025, "cached_input": 0.0005},
        "anthropic/claude-opus-4-6": {"input": 0.005, "output": 0.025, "cached_input": 0.0005},
        "anthropic/claude-sonnet-4.6": {"input": 0.003, "output": 0.015, "cached_input": 0.0003},
        "anthropic/claude-sonnet-4-6": {"input": 0.003, "output": 0.015, "cached_input": 0.0003},
        "anthropic/claude-opus-4.5": {"input": 0.005, "output": 0.025, "cached_input": 0.0005},
        "anthropic/claude-opus-4-5": {"input": 0.005, "output": 0.025, "cached_input": 0.0005},
        "anthropic/claude-sonnet-4.5": {"input": 0.003, "output": 0.015, "cached_input": 0.0003},
        "anthropic/claude-sonnet-4-5": {"input": 0.003, "output": 0.015, "cached_input": 0.0003},
        "anthropic/claude-haiku-4.5": {"input": 0.001, "output": 0.005, "cached_input": 0.0001},
        "anthropic/claude-haiku-4-5": {"input": 0.001, "output": 0.005, "cached_input": 0.0001},
        "anthropic/claude-3.5-sonnet": {"input": 0.003, "output": 0.015, "cached_input": 0.0003},
        "anthropic/claude-3-haiku": {"input": 0.00025, "output": 0.00125, "cached_input": 0.000025},
        # Google AI / Vertex AI (cached input = 75% discount, except Argon and Neon at 95%)
        # Argon intro rates through 2026-11-30; $4/$20 per 1M after that.
        # Neon: $3/$15 per 1M, cached input $0.15 (Gemini API pricing page, 2026-11-29).
        "google/gemini-4-neon": {"input": 0.003, "output": 0.015, "cached_input": 0.00015},
        "google/gemini-4-argon": {"input": 0.002, "output": 0.010, "cached_input": 0.0001},
        "google/gemini-3.8-flash": {"input": 0.00075, "output": 0.00375, "cached_input": 0.000075},
        "google/gemini-3.6-flash": {"input": 0.00075, "output": 0.00375, "cached_input": 0.000075},
        "google/gemini-3.5-flash-lite": {"input": 0.0003, "output": 0.0025, "cached_input": 0.00003},
        "google/gemini-3.5-flash": {"input": 0.0015, "output": 0.009, "cached_input": 0.00015},
        "google/gemini-3.1-pro-preview": {"input": 0.002, "output": 0.012, "cached_input": 0.0005},
        "google/gemini-3.1-flash-lite-preview": {"input": 0.00025, "output": 0.0015, "cached_input": 0.0000625},
        "google/gemini-3-flash": {"input": 0.0005, "output": 0.003, "cached_input": 0.000125},
        "google/gemini-2.5-pro": {"input": 0.00125, "output": 0.01, "cached_input": 0.0003125},
        "google/gemini-2.5-flash": {"input": 0.0003, "output": 0.0025, "cached_input": 0.000075},
        "google/gemini-2.5-flash-lite": {"input": 0.0001, "output": 0.0004, "cached_input": 0.000025},
        "vertex/gemini-4-neon": {"input": 0.003, "output": 0.015, "cached_input": 0.00015},
        "vertex/gemini-4-argon": {"input": 0.002, "output": 0.010, "cached_input": 0.0001},
        "vertex/gemini-3.8-flash": {"input": 0.00075, "output": 0.00375, "cached_input": 0.000075},
        "vertex/gemini-3.6-flash": {"input": 0.00075, "output": 0.00375, "cached_input": 0.000075},
        "vertex/gemini-3.5-flash-lite": {"input": 0.0003, "output": 0.0025, "cached_input": 0.00003},
        "vertex/gemini-3.5-flash": {"input": 0.0015, "output": 0.009, "cached_input": 0.00015},
        "vertex/gemini-3.1-pro-preview": {"input": 0.002, "output": 0.012, "cached_input": 0.0005},
        "vertex/gemini-3.1-flash-lite-preview": {"input": 0.00025, "output": 0.0015, "cached_input": 0.0000625},
        "vertex/gemini-3-flash": {"input": 0.0005, "output": 0.003, "cached_input": 0.000125},
        "vertex/gemini-2.5-pro": {"input": 0.00125, "output": 0.01, "cached_input": 0.0003125},
        "vertex/gemini-2.5-flash": {"input": 0.0003, "output": 0.0025, "cached_input": 0.000075},
        "vertex/gemini-2.5-flash-lite": {"input": 0.0001, "output": 0.0004, "cached_input": 0.000025},
        # Ollama (local, free)
        "ollama/llama3.1": {"input": 0.0, "output": 0.0},
        "ollama/qwen2.5": {"input": 0.0, "output": 0.0},
        # Default fallback
        "default": {"input": 0.001, "output": 0.002},
    }

    @classmethod
    def count_tokens(cls, text: str, model_name: str = "gpt-4") -> int:
        """Count tokens in text using tiktoken"""
        try:
            if "gpt-4o" in model_name:
                encoding_name = "o200k_base"
            elif "gpt-4" in model_name or "gpt-3.5" in model_name:
                encoding_name = "cl100k_base"
            else:
                encoding_name = "cl100k_base"

            encoding = tiktoken.get_encoding(encoding_name)
            return len(encoding.encode(str(text)))

        except Exception as e:
            logger.warning(
                f"Error counting tokens: {e}. Using character-based estimation."
            )
            # Fallback: rough estimation (1 token ≈ 4 characters)
            return len(str(text)) // 4

    @classmethod
    def count_tokens_from_messages(
        cls, messages: Any, model_name: str = "gpt-4"
    ) -> int:
        """Count tokens from message objects"""
        try:
            total_tokens = 0

            if isinstance(messages, list):
                for message in messages:
                    if hasattr(message, "content"):
                        # Handle multimodal content
                        if isinstance(message.content, list):
                            for content_part in message.content:
                                if isinstance(content_part, dict):
                                    if content_part.get("type") == "text":
                                        total_tokens += cls.count_tokens(
                                            content_part.get("text", ""), model_name
                                        )
                                    elif content_part.get("type") == "image_url":
                                        # Images roughly cost 85 tokens per image for vision models
                                        total_tokens += 85
                                elif isinstance(content_part, str):
                                    total_tokens += cls.count_tokens(
                                        content_part, model_name
                                    )
                        else:
                            total_tokens += cls.count_tokens(
                                str(message.content), model_name
                            )
                    elif hasattr(message, "text"):
                        total_tokens += cls.count_tokens(message.text, model_name)
                    else:
                        total_tokens += cls.count_tokens(str(message), model_name)
            else:
                total_tokens = cls.count_tokens(str(messages), model_name)

            return total_tokens

        except Exception as e:
            logger.warning(f"Error counting tokens from messages: {e}")
            return cls.count_tokens(str(messages), model_name)

    # Cross-region premium charged by Bedrock geo CRIS profiles and Vertex non-global
    # endpoints, relative to the global/direct list price. AWS + Google both publish ~10%.
    _REGIONAL_PREMIUM_MULTIPLIER = 1.10

    @classmethod
    def _resolve_regional_premium(cls, provider_mode: Optional[str], model_name: str) -> float:
        """Return the price multiplier for the deployment's endpoint (1.0 = no premium).

        Only regional endpoints carry a premium; global endpoints bill at the direct rate.
        """
        native = model_name.removeprefix("bedrock/")
        if native in SONNET_55_PROFILE_GEOS:
            return 1.0 if SONNET_55_PROFILE_GEOS[native] == "global" else cls._REGIONAL_PREMIUM_MULTIPLIER
        if model_name == SONNET_55_PICK:
            provider_mode = "bedrock"  # The picker pins Bedrock even in direct mode.
        if native in ERGO_PROFILES:
            return 1.0  # The profile-specific row already includes any regional premium.
        mode = (provider_mode or "").lower()

        # Bedrock: Aurora routes through geo CRIS (us./eu./apac.) which is +10% over global.
        # Region falls back the same way the Bedrock provider resolves it. An explicit
        # global profile (region "global") bills at the direct rate, so no premium there.
        if mode == "bedrock":
            region = (
                os.getenv("BEDROCK_REGION")
                or os.getenv("AWS_REGION")
                or os.getenv("AWS_DEFAULT_REGION")
                or ""
            ).lower()
            if region == "global":
                return 1.0
            return cls._REGIONAL_PREMIUM_MULTIPLIER

        # Vertex: non-global (regional/EU) endpoints are +10%. The provider defaults to
        # the global endpoint (VERTEX_AI_LOCATION=global), which bills at the direct rate.
        if mode == "vertex" and "vertex" in model_name.lower():
            location = os.getenv("VERTEX_AI_LOCATION", "global").lower()
            if location and location != "global":
                return cls._REGIONAL_PREMIUM_MULTIPLIER
            return 1.0

        # Direct / OpenRouter / everything else: no cloud-reseller premium.
        return 1.0

    @classmethod
    def _claude_pricing(cls, model_name: str) -> Optional[Dict[str, float]]:
        """Static row for any spelling of a Claude id, keyed as ``anthropic/<family>``."""
        family = claude_family(model_name)
        if not family.startswith("claude"):
            return None
        # Table keys use both spellings: claude-sonnet-4-5 and claude-sonnet-4.5
        dotted = re.sub(r"-(\d)-(\d)$", r"-\1.\2", family)
        return cls.MODEL_PRICING.get(f"anthropic/{family}") or cls.MODEL_PRICING.get(
            f"anthropic/{dotted}"
        )

    @staticmethod
    def _cache_write_multiplier(model_name: str) -> float:
        # Claude bills a 25% premium to write the prompt cache; OpenAI/Gemini don't
        return 1.25 if "claude" in (model_name or "").lower() else 1.0

    @classmethod
    def calculate_cost(
        cls,
        input_tokens: int,
        output_tokens: int,
        model_name: str,
        use_dynamic_pricing: bool = True,
        provider_mode: Optional[str] = None,
        cached_input_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> float:
        """Calculate estimated cost based on token usage and model pricing.

        Pricing resolution order:
        1. OpenRouter mode -> OpenRouter dynamic pricing API
        2. Direct mode, Google/Vertex models -> Google Cloud Billing Catalog API
        3. Static MODEL_PRICING table (all providers, always available)
        4. Default fallback

        When cached_input_tokens > 0, those tokens are charged at the
        discounted cached_input rate instead of the full input rate.
        cache_write_tokens (subset of input_tokens) are charged at the cache-write
        rate: 1.25x input for Claude, plain input for providers with free writes.

        Platform surcharge: Bedrock and Vertex resell Anthropic/Google models at
        the same rate as direct ONLY on their global endpoints. Aurora's Bedrock
        provider routes through *regional* cross-region inference profiles
        (us./eu./apac.), and Vertex non-global endpoints are billed at a ~10%
        premium over the global/direct list price. When the deployment is on such
        a regional endpoint we scale the static rate up by that premium so billing
        matches the customer's actual cloud invoice.
        """
        if provider_mode is None:
            provider_mode = os.getenv("LLM_PROVIDER_MODE")

        model_name = ergo_catalog_id(model_name)

        try:
            pricing = None
            # The regional premium is baked into the static list price only; dynamic
            # OpenRouter / GCP-billing rates already reflect the real per-endpoint price.
            using_static_pricing = False

            if use_dynamic_pricing:
                if (provider_mode == "openrouter" and model_name.removeprefix("bedrock/") not in ERGO_PROFILES
                        and not is_bedrock_sonnet_55(model_name)):
                    try:
                        pricing_service = get_pricing_service()
                        pricing = pricing_service.get_model_pricing(model_name)
                        logger.debug(f"Using OpenRouter dynamic pricing for {model_name}: {pricing}")
                    except Exception as e:
                        logger.warning(
                            f"Failed to get OpenRouter dynamic pricing for {model_name}: {e}"
                        )
                elif any(kw in model_name.lower() for kw in ("gemini", "google", "vertex")):
                    # Only call GCP Billing Catalog API for Google/Gemini models
                    try:
                        provider_svc = get_provider_pricing_service()
                        pricing = provider_svc.get_model_pricing(model_name)
                        if pricing:
                            logger.debug(f"Using provider billing API pricing for {model_name}: {pricing}")
                    except Exception as e:
                        logger.debug(
                            f"Provider billing API unavailable for {model_name}: {e}"
                        )

            if not pricing:
                using_static_pricing = True
                pricing = cls.MODEL_PRICING.get(model_name)

                # Explicit Bedrock ids (bedrock/eu.anthropic.claude-...-v1:0) share the
                # Anthropic list price; without this they fell to the default row
                if not pricing:
                    pricing = cls._claude_pricing(model_name)

                if not pricing:
                    base_model = model_name.split(".")[0].split("-v")[0]
                    pricing = cls.MODEL_PRICING.get(base_model)

                if not pricing:
                    pricing = cls.MODEL_PRICING["default"]
                    logger.info(
                        f"Using default static pricing for unknown model: {model_name}"
                    )
                else:
                    logger.debug(f"Using static pricing for {model_name}: {pricing}")

            # Regional cloud endpoints (Bedrock geo CRIS, Vertex non-global) bill ~10%
            # above the global/direct list price baked into the static table. Only adjust
            # the static path: the OpenRouter/GCP-billing dynamic paths already return the
            # real per-endpoint rate. A global endpoint (BEDROCK_REGION=global) resolves to
            # 1.0, so the `> 1.0` guard skips it without an exact float equality check.
            premium = cls._resolve_regional_premium(provider_mode, model_name)
            if using_static_pricing and premium > 1.0:
                pricing = {k: v * premium for k, v in pricing.items()}
                logger.debug(
                    f"Applied {premium:.2f}x regional endpoint premium for {model_name} ({provider_mode})"
                )

            # Haiku 5.5 bills 5x past 100K prompt tokens: input, output, reads, and writes
            if (
                using_static_pricing
                and input_tokens > 100_000
                and claude_family(model_name) == "claude-haiku-5-5"
            ):
                pricing = {k: v * 5 for k, v in pricing.items()}

            # Writes are a subset of input_tokens, so cap them at what reads left over
            cache_write_tokens = min(
                max(cache_write_tokens, 0), max(input_tokens - cached_input_tokens, 0)
            )
            non_cached_input = max(
                input_tokens - cached_input_tokens - cache_write_tokens, 0
            )
            input_cost = (non_cached_input / 1000) * pricing["input"]
            if cached_input_tokens > 0 and "cached_input" in pricing:
                input_cost += (cached_input_tokens / 1000) * pricing["cached_input"]
            elif cached_input_tokens > 0:
                input_cost += (cached_input_tokens / 1000) * pricing["input"]
            if cache_write_tokens > 0:
                write_rate = pricing.get("cache_write")
                if write_rate is None:
                    write_rate = pricing["input"] * cls._cache_write_multiplier(model_name)
                input_cost += (cache_write_tokens / 1000) * write_rate
            output_cost = (output_tokens / 1000) * pricing["output"]

            return round(input_cost + output_cost, 6)

        except Exception as e:
            logger.warning(f"Error calculating cost: {e}")
            return 0.0

    @classmethod
    def extract_usage_from_response(cls, response: Any) -> Dict[str, int]:
        """Extract token usage from API response when available"""
        try:
            usage = {
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_input_tokens": 0,
                "cache_write_tokens": 0,
            }

            # Try to extract from various response formats
            # 1 Newer OpenRouter / OpenAI style: usage_metadata dict
            if hasattr(response, "usage_metadata") and response.usage_metadata:
                norm = normalize_usage(response.usage_metadata)
                usage["input_tokens"] = norm.input_tokens
                usage["output_tokens"] = norm.output_tokens
                usage["cached_input_tokens"] = norm.cache_read_tokens
                usage["cache_write_tokens"] = norm.cache_write_tokens

            # 2 Traditional attribute-based usage object
            elif hasattr(response, "usage"):
                if hasattr(response.usage, "prompt_tokens"):
                    usage["input_tokens"] = response.usage.prompt_tokens
                if hasattr(response.usage, "completion_tokens"):
                    usage["output_tokens"] = response.usage.completion_tokens
                if hasattr(response.usage, "prompt_tokens_details"):
                    details = response.usage.prompt_tokens_details
                    if hasattr(details, "cached_tokens"):
                        usage["cached_input_tokens"] = details.cached_tokens

            # 3 Dict-based responses (e.g. OpenAI v1 chat API style)
            elif isinstance(response, dict):
                # Prefer nested usage_metadata first
                if "usage_metadata" in response and response["usage_metadata"]:
                    norm = normalize_usage(response["usage_metadata"])
                    usage["input_tokens"] = norm.input_tokens
                    usage["output_tokens"] = norm.output_tokens
                    usage["cached_input_tokens"] = norm.cache_read_tokens
                    usage["cache_write_tokens"] = norm.cache_write_tokens
                elif "usage" in response:
                    usage_data = response["usage"]
                    usage["input_tokens"] = usage_data.get("prompt_tokens", 0)
                    usage["output_tokens"] = usage_data.get("completion_tokens", 0)

            return usage

        except Exception as e:
            logger.warning(f"Error extracting usage from response: {e}")
            return {
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_input_tokens": 0,
                "cache_write_tokens": 0,
            }

    @classmethod
    def store_usage(cls, usage: LLMUsage) -> bool:
        """Store LLM usage data in the database"""
        try:
            with db_pool.get_user_connection() as conn:
                cursor = conn.cursor()

                resolved_org_id = set_rls_context(cursor, conn, usage.user_id, log_prefix="[LLMUsage:store]")
                if not resolved_org_id:
                    logger.error("[LLMUsage:store] Cannot store usage — org_id unresolvable for user %s", usage.user_id)
                    return False
                usage.org_id = resolved_org_id

                # Insert usage record
                cursor.execute(
                    """
                    INSERT INTO llm_usage_tracking (
                        user_id, org_id, session_id, model_name, api_provider, request_type,
                        input_tokens, output_tokens, estimated_cost, response_time_ms,
                        error_message, request_metadata,
                        cache_read_tokens, cache_write_tokens
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                    (
                        usage.user_id,
                        usage.org_id,
                        usage.session_id,
                        usage.model_name,
                        usage.api_provider,
                        usage.request_type,
                        usage.input_tokens,
                        usage.output_tokens,
                        usage.estimated_cost,
                        usage.response_time_ms,
                        usage.error_message,
                        json.dumps(usage.request_metadata)
                        if usage.request_metadata
                        else None,
                        usage.cache_read_tokens,
                        usage.cache_write_tokens,
                    ),
                )

                conn.commit()
                logger.info(
                    f"Stored LLM usage: {usage.model_name} - {usage.input_tokens}+{usage.output_tokens} tokens "
                    f"(cache read={usage.cache_read_tokens}, write={usage.cache_write_tokens}) - ${usage.estimated_cost:.6f}"
                )
                
                # Clear API cost cache for this user to force refresh on next cost check
                try:
                    from utils.billing.billing_cache import clear_user_cache

                    clear_user_cache(usage.user_id)
                    logger.debug(f"Cleared API cost cache for user {usage.user_id} after new usage record")
                except Exception as cache_error:
                    logger.warning(f"Failed to clear API cost cache after usage store: {cache_error}")

                # Report usage to marketplace metering (no-op unless hooks are configured).
                # Implementations must be non-blocking (buffer + flush pattern).
                try:
                    from utils.hooks import get_hook
                    get_hook("report_usage")(usage.org_id, usage.estimated_cost, {
                        "model": usage.model_name,
                        "input_tokens": usage.input_tokens,
                        "output_tokens": usage.output_tokens,
                    })
                except Exception as hook_err:
                    logger.debug("report_usage hook error (non-fatal): %s", hook_err)

                return True

        except Exception as e:
            logger.error(f"Error storing LLM usage: {e}")
            return False

    @classmethod
    def track_llm_call(
        cls,
        user_id: str,
        session_id: Optional[str],
        model_name: str,
        request_type: str,
        prompt: Any,
        response: Any = None,
        start_time: Optional[float] = None,
        error_message: Optional[str] = None,
        api_provider: str = "openrouter",
        provider_mode: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> bool:
        """
        Track a complete LLM API call with token counting and cost calculation

        Args:
            user_id: User identifier
            session_id: Chat session identifier (optional)
            model_name: Name of the model used
            request_type: Type of request (classify_query, generate_sql, etc.)
            prompt: Input prompt/messages
            response: API response (optional)
            start_time: Request start time for calculating response time
            error_message: Error message if request failed
            api_provider: API provider (default: openrouter)
        """
        try:
            # Count input tokens
            input_tokens = cls.count_tokens_from_messages(prompt, model_name)

            # Count output tokens
            output_tokens = 0
            cached_input_tokens = 0
            cache_write_tokens = 0
            if response:
                # Try to extract from API response first
                usage_data = cls.extract_usage_from_response(response)
                if usage_data["input_tokens"] > 0:
                    input_tokens = usage_data["input_tokens"]
                cached_input_tokens = usage_data.get("cached_input_tokens", 0)
                cache_write_tokens = usage_data.get("cache_write_tokens", 0)
                if usage_data["output_tokens"] > 0:
                    output_tokens = usage_data["output_tokens"]
                else:
                    # Fallback to counting response text
                    if hasattr(response, "content"):
                        output_tokens = cls.count_tokens(
                            str(response.content), model_name
                        )
                    elif isinstance(response, dict) and "content" in response:
                        output_tokens = cls.count_tokens(
                            str(response["content"]), model_name
                        )
                    else:
                        output_tokens = cls.count_tokens(str(response), model_name)

            # Calculate cost
            estimated_cost = cls.calculate_cost(
                input_tokens, output_tokens, model_name,
                cached_input_tokens=cached_input_tokens,
                cache_write_tokens=cache_write_tokens,
                provider_mode=provider_mode,
            )

            # Calculate response time
            response_time_ms = (
                int((time.time() - start_time) * 1000) if start_time else 0
            )

            # Create usage record
            usage = LLMUsage(
                user_id=user_id,
                session_id=session_id,
                model_name=model_name,
                api_provider=api_provider,
                request_type=request_type,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost=estimated_cost,
                response_time_ms=response_time_ms,
                org_id=org_id,
                error_message=error_message,
                request_metadata={
                    "has_images": cls._has_image_content(prompt),
                    "message_count": len(prompt) if isinstance(prompt, list) else 1,
                },
                cache_read_tokens=cached_input_tokens,
                cache_write_tokens=cache_write_tokens,
            )

            # Store in database
            return cls.store_usage(usage)

        except Exception as e:
            logger.error(f"Error tracking LLM call: {e}")
            return False

    @classmethod
    def _has_image_content(cls, prompt: Any) -> bool:
        """Check if the prompt contains image content"""
        try:
            if isinstance(prompt, list):
                for message in prompt:
                    if hasattr(message, "content") and isinstance(
                        message.content, list
                    ):
                        for content_part in message.content:
                            if (
                                isinstance(content_part, dict)
                                and content_part.get("type") == "image_url"
                            ):
                                return True
            elif hasattr(prompt, "content") and isinstance(prompt.content, list):
                for content_part in prompt.content:
                    if (
                        isinstance(content_part, dict)
                        and content_part.get("type") == "image_url"
                    ):
                        return True
            return False
        except Exception:
            return False

    @classmethod
    def get_user_usage_summary(cls, user_id: str, days: int = 30) -> Dict[str, Any]:
        """Get usage summary for a user over the specified number of days"""
        try:
            with db_pool.get_user_connection() as conn:
                cursor = conn.cursor()
                set_rls_context(cursor, conn, user_id, log_prefix="[LLMUsage]")

                # Get LLM summary statistics (exclude non-LLM cost rows)
                cursor.execute(
                    """
                    SELECT 
                        COUNT(*) as total_requests,
                        SUM(input_tokens) as total_input_tokens,
                        SUM(output_tokens) as total_output_tokens,
                        SUM(total_tokens) as total_tokens,
                        SUM(estimated_cost) as total_cost,
                        AVG(response_time_ms) as avg_response_time,
                        COUNT(DISTINCT model_name) as unique_models,
                        COUNT(DISTINCT session_id) as unique_sessions
                    FROM llm_usage_tracking
                    WHERE user_id = %s 
                    AND timestamp >= NOW() - INTERVAL '%s days'
                    AND request_type NOT LIKE '%%\\_cost' ESCAPE '\\'
                """,
                    (user_id, days),
                )

                summary = cursor.fetchone()

                # Get LLM usage by model (exclude non-LLM cost rows)
                cursor.execute(
                    """
                    SELECT 
                        model_name,
                        COUNT(*) as requests,
                        SUM(total_tokens) as tokens,
                        SUM(estimated_cost) as cost
                    FROM llm_usage_tracking
                    WHERE user_id = %s 
                    AND timestamp >= NOW() - INTERVAL '%s days'
                    AND request_type NOT LIKE '%%\\_cost' ESCAPE '\\'
                    GROUP BY model_name
                    ORDER BY cost DESC
                """,
                    (user_id, days),
                )

                model_usage = cursor.fetchall()

                return {
                    "summary": {
                        "total_requests": summary[0] or 0,
                        "total_input_tokens": summary[1] or 0,
                        "total_output_tokens": summary[2] or 0,
                        "total_tokens": summary[3] or 0,
                        "total_cost": float(summary[4]) if summary[4] else 0.0,
                        "avg_response_time_ms": float(summary[5])
                        if summary[5]
                        else 0.0,
                        "unique_models": summary[6] or 0,
                        "unique_sessions": summary[7] or 0,
                    },
                    "by_model": [
                        {
                            "model_name": row[0],
                            "requests": row[1],
                            "tokens": row[2],
                            "cost": float(row[3]),
                        }
                        for row in model_usage
                    ],
                }

        except Exception as e:
            logger.error(f"Error getting usage summary: {e}")
            return {"summary": {}, "by_model": []}

    @classmethod
    def get_pricing_info(cls) -> Dict[str, Any]:
        """Get information about current pricing sources and cache status"""
        provider_mode = os.getenv("LLM_PROVIDER_MODE")

        if provider_mode != "openrouter":
            provider_cache = {}
            gemini_dynamic = False
            try:
                provider_svc = get_provider_pricing_service()
                provider_cache = provider_svc.get_cache_info()
                gemini_dynamic = provider_cache.get("models_cached", 0) > 0
            except Exception as e:
                logger.debug("Could not fetch provider pricing cache info: %s", e)

            return {
                "dynamic_pricing_enabled": gemini_dynamic,
                "pricing_source": "provider_billing_api+static"
                if gemini_dynamic
                else "static",
                "fallback_models_count": len(cls.MODEL_PRICING),
                "provider_mode": provider_mode,
                "provider_cache": provider_cache,
                "note": "Dynamic billing API pricing applies to Google/Gemini models only; "
                "Anthropic and OpenAI use static rates.",
            }

        try:
            pricing_service = get_pricing_service()
            cache_info = pricing_service.get_cache_info()

            return {
                "dynamic_pricing_enabled": True,
                "cache_info": cache_info,
                "fallback_models_count": len(cls.MODEL_PRICING),
                "pricing_source": "openrouter_api"
                if cache_info.get("has_api_key")
                else "static_fallback",
            }
        except Exception as e:
            # Log full exception details on the server, but do not expose them to clients
            logger.warning("Error getting pricing info", exc_info=True)
            return {
                "dynamic_pricing_enabled": False,
                # Return a generic error message that does not reveal internal details
                "error": "Failed to load dynamic pricing data",
                "fallback_models_count": len(cls.MODEL_PRICING),
                "pricing_source": "static_fallback",
            }

    @classmethod
    def refresh_pricing(cls) -> bool:
        """Manually refresh pricing from OpenRouter API"""
        try:
            pricing_service = get_pricing_service()
            return pricing_service.refresh_pricing()
        except Exception as e:
            logger.error(f"Error refreshing pricing: {e}")
            return False


def tracked_invoke(
    llm,
    messages,
    *,
    user_id: str,
    session_id: Optional[str] = None,
    model_name: str,
    request_type: str,
    api_provider: Optional[str] = None,
    provider_mode: Optional[str] = None,
    org_id: Optional[str] = None,
):
    """Invoke an LLM and automatically track the usage.

    Drop-in replacement for ``llm.invoke(messages)`` that records tokens
    and cost into ``llm_usage_tracking`` via ``LLMUsageTracker.track_llm_call``.
    Returns the raw LLM response so callers work exactly as before.
    """
    start_time = time.time()
    error_message = None
    response = None
    resolved_provider = api_provider or os.getenv("LLM_PROVIDER_MODE", "direct")
    try:
        response = llm.invoke(messages)
        return response
    except Exception as e:
        error_message = str(e)
        raise
    finally:
        try:
            LLMUsageTracker.track_llm_call(
                user_id=user_id,
                session_id=session_id,
                model_name=model_name,
                request_type=request_type,
                prompt=messages,
                response=response,
                start_time=start_time,
                error_message=error_message,
                api_provider=resolved_provider,
                provider_mode=provider_mode,
                org_id=org_id,
            )
        except Exception as track_err:
            logger.warning(f"Failed to track LLM usage for {request_type}: {track_err}")
