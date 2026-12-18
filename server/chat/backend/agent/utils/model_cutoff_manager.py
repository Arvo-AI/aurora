"""
Model Knowledge Cutoff Manager

Provides automatic web search triggering based on model training data cutoffs.
Maps model names to their knowledge cutoff dates and determines if searches are needed.
"""

import re
import logging
from datetime import datetime, timezone
from typing import Dict, Optional, Tuple
from dataclasses import dataclass

from chat.backend.agent.bedrock_sonnet import SONNET_55, SONNET_55_PICK, is_bedrock_sonnet_55
from chat.backend.agent.ergo import ERGO_OPENROUTER_ID, ERGO_PROFILES, ergo_catalog_id

logger = logging.getLogger(__name__)

# Longer prefixes first: "us." is a prefix of "us-gov."
_BEDROCK_PROFILE_GEOS = ("us-gov.", "global.", "apac.", "us.", "eu.", "jp.", "au.", "ca.")
# Bedrock dated ids, e.g. ``-20251001-v1:0``, so they still match the family row
_BEDROCK_VERSION_SUFFIX = re.compile(r"(-\d{8})?(-v\d+(:\d+)?)?$")


@dataclass
class ModelInfo:
    """Information about a language model"""

    name: str
    provider: str
    knowledge_cutoff: datetime
    supports_vision: bool = False
    supports_reasoning: bool = False


class ModelCutoffManager:
    """
    Manages model knowledge cutoffs and determines when web searches are needed.

    This class maintains a comprehensive mapping of AI models to their training
    data cutoff dates and provides logic to automatically trigger web searches
    when queries involve information beyond a model's knowledge.
    """

    def __init__(self):
        self.models = self._initialize_model_mappings()
        logger.info(f"Initialized ModelCutoffManager with {len(self.models)} models")

    @staticmethod
    def _normalize(model_name: str) -> str:
        """Collapse provider spellings of one model to one comparable form.

        ``bedrock/jp.anthropic.claude-haiku-5-5`` and ``anthropic/claude-haiku-5.5``
        both become ``anthropic/claude-haiku-5-5``.
        """
        name = model_name
        # An explicit Bedrock profile id otherwise keeps its geo prefix and misses the row
        if name.startswith("bedrock/"):
            rest = name[len("bedrock/"):]
            for geo in _BEDROCK_PROFILE_GEOS:
                prefix = f"{geo}anthropic."
                if rest.startswith(prefix):
                    name = f"anthropic/{rest[len(prefix):]}"
                    break
        name = name.replace(".", "-")
        if name.startswith("anthropic/"):
            vendor, _, model_id = name.partition("/")
            name = f"{vendor}/{_BEDROCK_VERSION_SUFFIX.sub('', model_id)}"
        return name

    def _initialize_model_mappings(self) -> Dict[str, ModelInfo]:
        """Initialize the comprehensive model mapping with knowledge cutoffs"""

        # Helper function to create datetime objects
        def cutoff_date(year: int, month: int, day: int = 1) -> datetime:
            return datetime(year, month, day, tzinfo=timezone.utc)

        # AWS publishes June 2026 (month precision); Ergo accepts text only.
        models = {
            SONNET_55_PICK: ModelInfo(SONNET_55, "bedrock", cutoff_date(2026, 6), True, True),
            ERGO_OPENROUTER_ID: ModelInfo("ergo-1.0", "openrouter", cutoff_date(2026, 6), supports_reasoning=True),
            **{
                f"bedrock/{p}": ModelInfo(p, "bedrock", cutoff_date(2026, 6), supports_reasoning=True)
                for p in ERGO_PROFILES
            },
        }

        # OpenAI Models (via OpenRouter)
        # Dates are the "knowledge cutoff" published on each model's page at
        # developers.openai.com/api/docs/models/<id> — verified, not inferred.
        openai_models = {
            # developers.openai.com/api/docs/models — "Knowledge cutoff Apr 30, 2026"
            "openai/gpt-6-astra": ModelInfo(
                "gpt-6-astra", "openai", cutoff_date(2026, 4, 30), True, True
            ),
            # All three GPT-5.6 tiers publish the same Feb 16, 2026 cutoff.
            "openai/gpt-5.6-sol": ModelInfo(
                "gpt-5.6-sol", "openai", cutoff_date(2026, 2, 16), True, True
            ),
            "openai/gpt-5.6-terra": ModelInfo(
                "gpt-5.6-terra", "openai", cutoff_date(2026, 2, 16), True, True
            ),
            "openai/gpt-5.6-luna": ModelInfo(
                "gpt-5.6-luna", "openai", cutoff_date(2026, 2, 16), True, True
            ),
            # models/gpt-5.5 — "Dec 01, 2025 knowledge cutoff"
            "openai/gpt-5.5": ModelInfo(
                "gpt-5.5", "openai", cutoff_date(2025, 12, 1), True, True
            ),
            # models/gpt-5.2 — "Aug 31, 2025 knowledge cutoff"
            "openai/gpt-5.2": ModelInfo(
                "gpt-5.2", "openai", cutoff_date(2025, 8, 31), True, True
            ),
        }

        # Anthropic Models (via OpenRouter)
        # Dates are the *reliable knowledge cutoff* published in Anthropic's
        # Transparency Hub (anthropic.com/transparency/model-report) and the models
        # overview table — verified, not inferred. Anthropic publishes two numbers per
        # model; we use the reliable-knowledge one (always <= training-data cutoff)
        # because it is the date past which the model stops answering dependably, which
        # is exactly the threshold that should trigger a web search.
        # Ids use the dotted (picker / OpenRouter) spelling; get_model_info normalizes
        # dots to dashes, so the native Anthropic / Bedrock spellings resolve here too
        # without a duplicate row per model.
        anthropic_models = {
            "anthropic/claude-opus-5.5": ModelInfo(
                "claude-opus-5-5", "anthropic", cutoff_date(2026, 6, 1), True, True
            ),
            "anthropic/claude-sonnet-5.5": ModelInfo(
                SONNET_55, "anthropic", cutoff_date(2026, 6), True, True
            ),
            "anthropic/claude-sonnet-5": ModelInfo(
                "claude-sonnet-5", "anthropic", cutoff_date(2026, 1, 1), True, True
            ),
            "anthropic/claude-haiku-5.5": ModelInfo(
                "claude-haiku-5-5", "anthropic", cutoff_date(2026, 6, 1), True, True
            ),
            "anthropic/claude-fable-5.1": ModelInfo(
                "claude-fable-5-1", "anthropic", cutoff_date(2026, 6, 1), True, True
            ),
            "anthropic/claude-fable-5": ModelInfo(
                "claude-fable-5", "anthropic", cutoff_date(2026, 1, 1), True, True
            ),
            # Previous generations — kept so a pinned older model still costs and
            # web-searches correctly. The 4.6/4.5 generation is much older than its
            # release date suggests: Anthropic lists May 2025 reliable knowledge for
            # Opus 4.6, Sonnet 4.6 and Opus 4.5, and Jan 2025 for Sonnet 4.5.
            "anthropic/claude-opus-4.7": ModelInfo(
                "claude-opus-4-7", "anthropic", cutoff_date(2026, 1, 1), True, True
            ),
            "anthropic/claude-opus-4.6": ModelInfo(
                "claude-opus-4-6", "anthropic", cutoff_date(2025, 5, 1), True, True
            ),
            "anthropic/claude-sonnet-4.6": ModelInfo(
                "claude-sonnet-4-6", "anthropic", cutoff_date(2025, 5, 1), True, True
            ),
            "anthropic/claude-haiku-4.5": ModelInfo(
                "claude-haiku-4-5", "anthropic", cutoff_date(2025, 2, 1), True, True
            ),
            "anthropic/claude-sonnet-4-5": ModelInfo(
                "claude-sonnet-4-5", "anthropic", cutoff_date(2025, 1, 1), True, True
            ),
            "anthropic/claude-opus-4-5": ModelInfo(
                "claude-opus-4-5", "anthropic", cutoff_date(2025, 5, 1), True, True
            ),
        }

        # Google / Vertex AI Models
        # Dates are the "knowledge cutoff" published on each DeepMind model card /
        # ai.google.dev model page — verified, not inferred.
        #
        # Caveat straight from Google: every Gemini 3.x card that lists a 2026 cutoff
        # adds "users can expect updated information for some domains while in others
        # they may experience the model's knowledge is limited to January 2025". We
        # store the headline date because that is what Google publishes, but the split
        # is why cloud/API queries should stay grounded via search regardless — the
        # cloud-keyword boosts in should_auto_search() cover that.
        google_models = {
            # Gemini 4 Neon model page: "Knowledge cutoff date: March 2026"
            "google/gemini-4-neon": ModelInfo(
                "gemini-4-neon", "google", cutoff_date(2026, 3, 1), True, True
            ),
            # Gemini 4 Argon card: "The knowledge cutoff for Gemini 4 is March 2026"
            "google/gemini-4-argon": ModelInfo(
                "gemini-4-argon", "google", cutoff_date(2026, 3, 1), True, True
            ),
            # Gemini 3.8 Flash card: "knowledge cutoff date ... is March 2026"
            "google/gemini-3.8-flash": ModelInfo(
                "gemini-3.8-flash", "google", cutoff_date(2026, 3, 1), True, True
            ),
            # Gemini 3.6 Flash card: March 2026 (up from Jan 2025 on 3.5 Flash)
            "google/gemini-3.6-flash": ModelInfo(
                "gemini-3.6-flash", "google", cutoff_date(2026, 3, 1), True, True
            ),
            # Gemini 3.5 Flash-Lite card: March 2026
            "google/gemini-3.5-flash-lite": ModelInfo(
                "gemini-3.5-flash-lite", "google", cutoff_date(2026, 3, 1), True, True
            ),
            # 3.5 Flash / 3.1 Pro defer their limitations to the Gemini 3 Pro card,
            # which states January 2025.
            "google/gemini-3.5-flash": ModelInfo(
                "gemini-3.5-flash", "google", cutoff_date(2025, 1, 1), True, True
            ),
            "google/gemini-3.1-pro-preview": ModelInfo(
                "gemini-3.1-pro-preview", "google", cutoff_date(2025, 1, 1), True, True
            ),
            # ai.google.dev lists "Knowledge cutoff January 2025" for both 2.5 models.
            "google/gemini-2.5-pro": ModelInfo(
                "gemini-2.5-pro", "google", cutoff_date(2025, 1, 1), True, True
            ),
            "google/gemini-2.5-flash": ModelInfo(
                "gemini-2.5-flash", "google", cutoff_date(2025, 1, 1), True, True
            ),
            "vertex/gemini-4-neon": ModelInfo(
                "gemini-4-neon", "vertex", cutoff_date(2026, 3, 1), True, True
            ),
            "vertex/gemini-4-argon": ModelInfo(
                "gemini-4-argon", "vertex", cutoff_date(2026, 3, 1), True, True
            ),
            "vertex/gemini-3.8-flash": ModelInfo(
                "gemini-3.8-flash", "vertex", cutoff_date(2026, 3, 1), True, True
            ),
            "vertex/gemini-3.6-flash": ModelInfo(
                "gemini-3.6-flash", "vertex", cutoff_date(2026, 3, 1), True, True
            ),
            "vertex/gemini-3.5-flash-lite": ModelInfo(
                "gemini-3.5-flash-lite", "vertex", cutoff_date(2026, 3, 1), True, True
            ),
            "vertex/gemini-3.5-flash": ModelInfo(
                "gemini-3.5-flash", "vertex", cutoff_date(2025, 1, 1), True, True
            ),
            "vertex/gemini-3.1-pro-preview": ModelInfo(
                "gemini-3.1-pro-preview", "vertex", cutoff_date(2025, 1, 1), True, True
            ),
            "vertex/gemini-2.5-pro": ModelInfo(
                "gemini-2.5-pro", "vertex", cutoff_date(2025, 1, 1), True, True
            ),
            "vertex/gemini-2.5-flash": ModelInfo(
                "gemini-2.5-flash", "vertex", cutoff_date(2025, 1, 1), True, True
            ),
        }

        # Combine all models
        models.update(openai_models)
        models.update(anthropic_models)
        models.update(google_models)

        # Add fallback patterns for partial matches
        self._add_fallback_patterns(models)

        return models

    def _add_fallback_patterns(self, models: Dict[str, ModelInfo]) -> None:
        """Add fallback patterns for model name matching"""
        # Only reached by models with no explicit entry above — which, by construction,
        # are always *older* than the newest listed generation, and in practice are
        # legacy ids (gpt-4o, claude-3-*, gemini-2.0-*). Each date below is the oldest
        # cutoff the vendor still publishes for that family, so an unlisted id errs
        # toward triggering web search instead of silently skipping it:
        #   gpt    — GPT-4o, "Oct 01, 2023 knowledge cutoff" (OpenAI model page)
        #   claude — Claude Opus 3, August 2023 (Anthropic Transparency Hub)
        #   gemini — Gemini 2.0 Flash, June 2024 (Google model docs)
        # Every current flagship has its own entry above, so raising these would only
        # ever mis-date legacy ids as fresher than they are.
        fallback_patterns = {
            "gpt": datetime(2023, 10, 1, tzinfo=timezone.utc),
            "claude": datetime(2023, 8, 1, tzinfo=timezone.utc),
            "gemini": datetime(2024, 6, 1, tzinfo=timezone.utc),
        }

        self.fallback_patterns = fallback_patterns

    def get_model_info(self, model_name: str) -> Optional[ModelInfo]:
        """
        Get model information for a given model name.

        Args:
            model_name: The model name (e.g., "openai/gpt-4o", "gpt-4", etc.)

        Returns:
            ModelInfo object if found, None otherwise
        """
        if not model_name:
            return None

        if is_bedrock_sonnet_55(model_name):
            return self.models[SONNET_55_PICK]
        model_name = ergo_catalog_id(model_name)
        # Direct lookup first
        if model_name in self.models:
            return self.models[model_name]

        # Try case-insensitive lookup
        model_name_lower = model_name.lower()
        for key, model_info in self.models.items():
            if key.lower() == model_name_lower:
                return model_info

        # Providers spell the same model both ways — OpenRouter/the picker use dots
        # (claude-opus-4.5) while native Anthropic/Bedrock ids use dashes
        # (claude-opus-4-5). Match across both spellings before falling back, or a
        # listed model silently loses its real cutoff and its vision/reasoning flags.
        normalized = self._normalize(model_name_lower)
        for key, model_info in self.models.items():
            if self._normalize(key.lower()) == normalized:
                return model_info

        # Try partial matching for fallback patterns
        for pattern, cutoff in self.fallback_patterns.items():
            if pattern in model_name_lower:
                logger.warning(
                    f"Using fallback cutoff for model {model_name} based on pattern {pattern}"
                )
                return ModelInfo(
                    name=model_name,
                    provider="unknown",
                    knowledge_cutoff=cutoff,
                    supports_vision=False,
                    supports_reasoning=False,
                )

        # If no match found, log warning and return conservative default
        logger.warning(f"Unknown model {model_name}, using conservative cutoff")
        return ModelInfo(
            name=model_name,
            provider="unknown",
            knowledge_cutoff=datetime(
                2023, 1, 1, tzinfo=timezone.utc
            ),  # Conservative default
            supports_vision=False,
            supports_reasoning=False,
        )

    def get_knowledge_cutoff(self, model_name: str) -> datetime:
        """
        Get the knowledge cutoff date for a specific model.

        Args:
            model_name: The model name

        Returns:
            datetime object representing the knowledge cutoff
        """
        model_info = self.get_model_info(model_name)
        return (
            model_info.knowledge_cutoff
            if model_info
            else datetime(2023, 1, 1, tzinfo=timezone.utc)
        )

    def needs_web_search(
        self,
        model_name: str,
        query: str,
        query_date: Optional[datetime] = None,
        time_sensitive_keywords: Optional[list] = None,
    ) -> Tuple[bool, str]:
        """
        Determine if a web search is needed based on the model's knowledge cutoff.

        Args:
            model_name: The model being used
            query: The user's query
            query_date: Specific date the query is about (if determinable)
            time_sensitive_keywords: Additional keywords that suggest current info needed

        Returns:
            Tuple of (needs_search: bool, reason: str)
        """
        model_info = self.get_model_info(model_name)
        if not model_info:
            return True, f"Unknown model {model_name}, searching to be safe"

        cutoff = model_info.knowledge_cutoff
        current_time = datetime.now(timezone.utc)

        # If query_date is provided and it's after the cutoff, search is needed
        if query_date and query_date > cutoff:
            return (
                True,
                f"Query date {query_date.strftime('%Y-%m-%d')} is after model cutoff {cutoff.strftime('%Y-%m-%d')}",
            )

        # Check for time-sensitive keywords in the query
        default_time_sensitive = [
            "latest",
            "recent",
            "current",
            "now",
            "today",
            "this year",
            "2024",
            "2025",
            "newest",
            "updated",
            "breaking",
            "just announced",
            "new release",
            "current version",
            "latest version",
            "as of",
            "recently released",
            "today's",
            "this month",
            "this week",
            "yesterday",
        ]

        keywords_to_check = (time_sensitive_keywords or []) + default_time_sensitive
        query_lower = query.lower()

        for keyword in keywords_to_check:
            if keyword in query_lower:
                return True, f"Query contains time-sensitive keyword: '{keyword}'"

        # Check for year references that are after the cutoff
        year_matches = re.findall(r"\b(20\d{2})\b", query)
        for year_str in year_matches:
            year = int(year_str)
            if year > cutoff.year or (year == cutoff.year and cutoff.month < 12):
                return (
                    True,
                    f"Query references year {year} which may be after model cutoff",
                )

        # Check if the query is about very recent events (within 3 months of cutoff)
        days_since_cutoff = (current_time - cutoff).days
        if days_since_cutoff > 90:  # 3 months
            # Check for indicators that the query might be about recent events
            recent_indicators = [
                "what happened",
                "news about",
                "updates on",
                "changes to",
                "announcement",
                "release",
                "launch",
                "outage",
                "incident",
            ]

            for indicator in recent_indicators:
                if indicator in query_lower:
                    return (
                        True,
                        f"Query may be about recent events and model cutoff is {days_since_cutoff} days old",
                    )

        return (
            False,
            f"Query appears to be within model knowledge (cutoff: {cutoff.strftime('%Y-%m-%d')})",
        )

    def should_auto_search(
        self, model_name: str, query: str, confidence_threshold: float = 0.7
    ) -> Tuple[bool, str, float]:
        """
        Advanced heuristic to determine if automatic web search should be triggered.

        Args:
            model_name: The model being used
            query: The user's query
            confidence_threshold: Confidence threshold for triggering search (0.0-1.0)

        Returns:
            Tuple of (should_search: bool, reason: str, confidence: float)
        """
        needs_search, reason = self.needs_web_search(model_name, query)

        if not needs_search:
            return False, reason, 0.0

        # Calculate confidence based on multiple factors
        confidence = 0.0
        factors = []

        model_info = self.get_model_info(model_name)
        cutoff = (
            model_info.knowledge_cutoff
            if model_info
            else datetime(2023, 1, 1, tzinfo=timezone.utc)
        )
        days_since_cutoff = (datetime.now(timezone.utc) - cutoff).days

        # Factor 1: Age of model cutoff
        if days_since_cutoff > 365:  # Over 1 year old
            confidence += 0.4
            factors.append("model_very_old")
        elif days_since_cutoff > 180:  # Over 6 months old
            confidence += 0.3
            factors.append("model_old")
        elif days_since_cutoff > 90:  # Over 3 months old
            confidence += 0.2
            factors.append("model_somewhat_old")

        # Factor 2: Time-sensitive keywords
        urgent_keywords = ["breaking", "latest", "current", "today", "now", "recent"]
        query_lower = query.lower()

        urgent_count = sum(1 for keyword in urgent_keywords if keyword in query_lower)
        if urgent_count > 0:
            confidence += min(0.3, urgent_count * 0.15)
            factors.append(f"urgent_keywords_{urgent_count}")

        # Factor 3: Technical/API queries (often change frequently)
        tech_keywords = [
            "api",
            "documentation",
            "error",
            "deprecated",
            "version",
            "changelog",
        ]
        tech_count = sum(1 for keyword in tech_keywords if keyword in query_lower)
        if tech_count > 0:
            confidence += min(0.2, tech_count * 0.1)
            factors.append(f"tech_keywords_{tech_count}")

        # Factor 4: Cloud provider specific (these change frequently - be aggressive!)
        cloud_keywords = [
            "aws",
            "azure",
            "gcp",
            "google cloud",
            "kubernetes",
            "terraform",
            "docker",
            "k8s",
            "ec2",
            "s3",
            "lambda",
            "cloudformation",
            "helm",
            "eks",
            "gke",
            "aks",
            "cloud run",
            "compute engine",
            "app service",
        ]
        cloud_count = sum(1 for keyword in cloud_keywords if keyword in query_lower)
        if cloud_count > 0:
            # Much higher confidence for cloud queries - they change rapidly
            confidence += min(0.5, cloud_count * 0.25)
            factors.append(f"cloud_keywords_{cloud_count}")

        # Factor 5: Political/current events queries (highly time-sensitive)
        political_keywords = [
            "president",
            "election",
            "government",
            "congress",
            "senate",
            "prime minister",
            "parliament",
            "politics",
            "vote",
            "campaign",
        ]
        political_count = sum(
            1 for keyword in political_keywords if keyword in query_lower
        )
        if political_count > 0:
            confidence += min(0.3, political_count * 0.2)
            factors.append(f"political_keywords_{political_count}")

        # Factor 6: Current events and news queries
        news_keywords = [
            "news",
            "event",
            "happening",
            "announcement",
            "report",
            "update",
        ]
        news_count = sum(1 for keyword in news_keywords if keyword in query_lower)
        if news_count > 0:
            confidence += min(0.2, news_count * 0.15)
            factors.append(f"news_keywords_{news_count}")

        # Special case: For cloud queries with older models, be very aggressive
        if cloud_count > 0 and days_since_cutoff > 180:  # Model older than 6 months
            confidence = max(
                confidence, 0.8
            )  # Ensure high confidence for cloud queries
            if "cloud_aggressive" not in factors:
                factors.append("cloud_aggressive")

        # Cap confidence at 1.0
        confidence = min(1.0, confidence)

        should_search = confidence >= confidence_threshold
        detailed_reason = f"{reason} (confidence: {confidence:.2f}, factors: {factors})"

        return should_search, detailed_reason, confidence

    def get_model_capabilities(self, model_name: str) -> Dict[str, bool]:
        """
        Get capabilities of a specific model.

        Args:
            model_name: The model name

        Returns:
            Dictionary of capabilities
        """
        model_info = self.get_model_info(model_name)
        if not model_info:
            return {"supports_vision": False, "supports_reasoning": False}

        return {
            "supports_vision": model_info.supports_vision,
            "supports_reasoning": model_info.supports_reasoning,
        }

    def list_models(self, provider: Optional[str] = None) -> Dict[str, ModelInfo]:
        """
        List all available models, optionally filtered by provider.

        Args:
            provider: Optional provider filter

        Returns:
            Dictionary of model name to ModelInfo
        """
        if provider:
            return {k: v for k, v in self.models.items() if v.provider == provider}
        return self.models.copy()


# Create a global instance for easy access
model_cutoff_manager = ModelCutoffManager()


def cutoff_date(year: int, month: int, day: int = 1) -> datetime:
    """Helper function to create UTC datetime objects for cutoff dates"""
    return datetime(year, month, day, tzinfo=timezone.utc)
