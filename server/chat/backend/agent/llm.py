import logging
import os
import time
from typing import Dict, Optional

from langchain_core.language_models import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from pydantic import BaseModel

from chat.backend.agent.model_mapper import ModelMapper
from chat.backend.agent.providers import create_chat_model
from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker
from chat.backend.agent.utils.message_content import extract_text_from_content
from chat.backend.agent.utils.usage_normalizer import normalize_usage

logger = logging.getLogger(__name__)


def _model_label(model) -> str:
    """Best-effort display name / pricing key for a chat model instance.

    ChatOpenAI exposes ``.model_name``; ChatBedrockConverse exposes ``.model_id``
    (``.model`` is only an input alias). Fall back gracefully so native Bedrock
    models don't ``AttributeError`` on logging or usage tracking.
    """
    return (
        getattr(model, "model_name", None)
        or getattr(model, "model_id", None)
        or getattr(model, "model", None)
        or str(model)
    )


class ModelConfig:
    """Centralized model configuration for all Aurora LLM usage.
    
    All model selections are defined here in one place for easy maintenance.
    Change these values to switch providers across the entire application.
    """
    
    # Opus 5.5 rejects a forced tool_choice, which Trigger RCA and /action pin on their
    # first turn. ForceToolChoice detects that rejection and retries with tool_choice=auto
    # plus an explicit prompt directive, so both flows still reach their tool.
    _DEFAULT_MODEL = "anthropic/claude-opus-5.5"

    # Primary models - configurable via env vars
    MAIN_MODEL = os.getenv("MAIN_MODEL") or _DEFAULT_MODEL
    VISION_MODEL = os.getenv("VISION_MODEL") or os.getenv("MAIN_MODEL") or _DEFAULT_MODEL

    # Background RCA model - configurable via RCA_MODEL env var, falls back to cost-based selection
    RCA_MODEL = os.getenv("RCA_MODEL") or (
        "anthropic/claude-haiku-5.5" if os.getenv("RCA_OPTIMIZE_COSTS", "true").lower() == "true"
        else _DEFAULT_MODEL
    )
    # Yes/no per Jira ticket. Unset uses the resolved RCA model, which is opus when cost optimization is off.
    JIRA_RCA_JUDGE_MODEL = os.getenv("JIRA_RCA_JUDGE_MODEL") or RCA_MODEL

    # Multi-agent RCA orchestrator — required when ORCHESTRATOR_ENABLED=true.
    # No fallback to MAIN_MODEL/RCA_MODEL: must be set explicitly.
    RCA_ORCHESTRATOR_MODEL = os.getenv("RCA_ORCHESTRATOR_MODEL") or None  # triage + synthesis
    RCA_SUBAGENT_MODEL = os.getenv("RCA_SUBAGENT_MODEL") or None          # sub-agents

    # Summarization models - configurable via env vars, fall back to MAIN_MODEL
    INCIDENT_REPORT_SUMMARIZATION_MODEL = os.getenv("SUMMARIZATION_MODEL") or os.getenv("MAIN_MODEL") or _DEFAULT_MODEL
    TOOL_OUTPUT_SUMMARIZATION_MODEL = os.getenv("SUMMARIZATION_MODEL") or os.getenv("MAIN_MODEL") or _DEFAULT_MODEL

    # Visualization extraction model
    VISUALIZATION_MODEL = os.getenv("MAIN_MODEL") or _DEFAULT_MODEL

    # Suggestion extraction
    SUGGESTION_MODEL = os.getenv("MAIN_MODEL") or _DEFAULT_MODEL

    # Email report generation
    EMAIL_REPORT_MODEL = os.getenv("MAIN_MODEL") or _DEFAULT_MODEL

    # Root-cause recurrence detection agent — falls back to MAIN_MODEL
    RECURRENCE_AGENT_MODEL = os.getenv("RECURRENCE_AGENT_MODEL") or os.getenv("MAIN_MODEL") or _DEFAULT_MODEL

    @staticmethod
    def monitor_model() -> str:
        """Strong model for writing a monitor a person asked for on the Monitoring page.

        That run has to work out what the person meant, find where it runs and
        how its failure shows, and leave a check that is right. It is worth the
        strongest model the install can call, whatever MAIN_MODEL and RCA_MODEL
        were turned down to for volume: it runs once per request a person makes.
        """
        override = (os.getenv("MONITOR_MODEL") or "").strip()
        if override:
            return override
        mode = (os.getenv("LLM_PROVIDER_MODE") or "direct").strip().lower()
        main = (os.getenv("MAIN_MODEL") or "").strip()
        # These providers serve the strongest Claude under this id.
        if mode in ("bedrock", "anthropic", "openrouter"):
            return ModelConfig._DEFAULT_MODEL
        # direct/auto: only when MAIN_MODEL is itself an Anthropic model (or unset,
        # which already means the default). Anything else, the operator's own
        # MAIN_MODEL is the strongest model this install is known to reach.
        if mode in ("direct", "auto") and (not main or main.startswith("anthropic/")):
            return ModelConfig._DEFAULT_MODEL
        return main or ModelConfig._DEFAULT_MODEL

    # Small models the active provider can call. The selector used to read
    # only the newest 200 memories, so the rest of a large bank never reached it.
    _SELECTOR_FLASH_LITE = "google/gemini-3.5-flash-lite"
    _SELECTOR_VERTEX_FLASH_LITE = "vertex/gemini-3.5-flash-lite"
    _SELECTOR_HAIKU = "anthropic/claude-haiku-5.5"
    _SELECTOR_OPENAI = "openai/gpt-5.6-luna"

    @staticmethod
    def memory_selector_model() -> str:
        """Fast model for the memory selector."""
        override = (os.getenv("MEMORY_SELECTOR_MODEL") or "").strip()
        # Operator pin wins, including a Bedrock gateway id only they have enabled.
        if override:
            return override

        mode = (os.getenv("LLM_PROVIDER_MODE") or "direct").strip().lower()
        # Flash-lite is the current small Gemini, and both of these providers can call it.
        if mode in ("openrouter", "google"):
            return ModelConfig._SELECTOR_FLASH_LITE
        # Vertex ids use a different prefix.
        if mode == "vertex":
            return ModelConfig._SELECTOR_VERTEX_FLASH_LITE
        # Luna is the current low-cost OpenAI model.
        if mode == "openai":
            return ModelConfig._SELECTOR_OPENAI
        # Gemini would leave this provider. Haiku 5.5 is the current fast Claude.
        if mode in ("bedrock", "anthropic"):
            return ModelConfig._SELECTOR_HAIKU

        # direct/auto: follow MAIN_MODEL's provider so a second API key isn't required.
        main = (os.getenv("MAIN_MODEL") or "").strip()
        # Ollama only serves a model the operator installed. Haiku is not one of them.
        if mode == "ollama" or main.startswith("ollama/"):
            return main
        # direct + bedrock/<id> is gateway mode. An anthropic/ id would hit Anthropic.
        if main.startswith("bedrock/"):
            return main

        prefix = main.split("/", 1)[0] if "/" in main else ""
        if prefix == "google":
            return ModelConfig._SELECTOR_FLASH_LITE
        if prefix == "vertex":
            return ModelConfig._SELECTOR_VERTEX_FLASH_LITE
        if prefix == "openai":
            return ModelConfig._SELECTOR_OPENAI
        return ModelConfig._SELECTOR_HAIKU


class LLMManager:
    def __init__(
        self,
        main_model: Optional[str] = None,
        vision_model: Optional[str] = None,
        provider_mode: Optional[str] = None,
    ):
        """
        Initialize LLM Manager with support for multiple provider modes.

        Args:
            main_model: Default model for general tasks (defaults to ModelConfig.MAIN_MODEL)
            vision_model: Model for vision/multimodal tasks (defaults to ModelConfig.VISION_MODEL)
            provider_mode: LLM provider mode ('direct', 'auto', 'openrouter')
                          Defaults to env LLM_PROVIDER_MODE or 'direct'
        """
        # Get provider mode from param or environment
        self.provider_mode = provider_mode or os.getenv("LLM_PROVIDER_MODE")

        # Initialize default LLMs using provider-aware factory
        self.main_llm = create_chat_model(
            main_model or ModelConfig.MAIN_MODEL,
            temperature=0.4,
            provider_mode=self.provider_mode,
        )
        # Vision-capable model for multimodal content
        self.vision_llm = create_chat_model(
            vision_model or ModelConfig.VISION_MODEL,
            temperature=0.4,
            provider_mode=self.provider_mode,
        )

        # Cache for dynamically created models
        self._model_cache = {}

    def _get_or_create_model(self, model_name: str) -> BaseChatModel:
        """Get or create a model instance for the specified model using provider-aware factory."""
        if model_name in self._model_cache:
            return self._model_cache[model_name]

        # Create new model instance using provider-aware factory
        model_instance = create_chat_model(
            model_name,
            temperature=0.4,
            provider_mode=self.provider_mode,
        )

        # Cache it for future use
        self._model_cache[model_name] = model_instance
        logger.info(
            f"Created new model instance: {model_name} (mode={self.provider_mode})"
        )

        return model_instance

    def _has_image_content(self, prompt: LanguageModelInput) -> bool:
        """Check if the prompt contains image content."""
        try:
            # Check if it's a list of messages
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
            # Check if it's a single message with multimodal content
            elif hasattr(prompt, "content") and isinstance(prompt.content, list):
                for content_part in prompt.content:
                    if (
                        isinstance(content_part, dict)
                        and content_part.get("type") == "image_url"
                    ):
                        return True
        except Exception as e:
            logger.debug(f"Error checking for image content: {e}")
        return False

    def _log_multimodal_content(self, prompt: LanguageModelInput):
        """Debug logging for multimodal content."""
        try:
            if isinstance(prompt, list):
                for i, message in enumerate(prompt):
                    if hasattr(message, "content") and isinstance(
                        message.content, list
                    ):
                        logger.info(
                            f"Message {i} has multimodal content with {len(message.content)} parts"
                        )
                        for j, part in enumerate(message.content):
                            if isinstance(part, dict):
                                if part.get("type") == "image_url":
                                    image_url = part.get("image_url", {}).get("url", "")
                                    logger.info(
                                        f"  Part {j}: Image URL length: {len(image_url)}, starts with: {image_url[:50]}..."
                                    )
                                else:
                                    logger.info(
                                        f"  Part {j}: {part.get('type', 'unknown')} - {str(part)[:100]}..."
                                    )
            elif hasattr(prompt, "content") and isinstance(prompt.content, list):
                logger.info(
                    f"Single message has multimodal content with {len(prompt.content)} parts"
                )
                for j, part in enumerate(prompt.content):
                    if isinstance(part, dict):
                        if part.get("type") == "image_url":
                            image_url = part.get("image_url", {}).get("url", "")
                            logger.info(
                                f"  Part {j}: Image URL length: {len(image_url)}, starts with: {image_url[:50]}..."
                            )
                        else:
                            logger.info(
                                f"  Part {j}: {part.get('type', 'unknown')} - {str(part)[:100]}..."
                            )
        except Exception as e:
            logger.error(f"Error logging multimodal content: {e}")

    def invoke(
        self,
        prompt: LanguageModelInput,
        output_struct: type[BaseModel] | None = None,
        selected_model: str | None = None,
        user_id: Optional[str] = None,
        session_id: Optional[str] = None,
        request_type: str = "general",
    ) -> Dict:
        """Invoke the LLM with the given prompt and return the response."""

        # Start timing for response time calculation
        start_time = time.time()

        # Debug logging for multimodal content
        has_images = self._has_image_content(prompt)
        if has_images:
            logger.info("Detected multimodal content")
            self._log_multimodal_content(prompt)

        # Determine which model to use
        if has_images:
            # For images, use vision model or selected model if it supports vision
            if selected_model:
                # Use selected model for images if provided
                logger.info(f"Using selected model for vision: {selected_model}")
                model = self._get_or_create_model(selected_model)
            else:
                logger.info(
                    f"Using default vision model: {_model_label(self.vision_llm)}"
                )
                model = self.vision_llm
        elif selected_model:
            # Use the model selected from frontend
            logger.info(f"Using selected model: {selected_model}")
            model = self._get_or_create_model(selected_model)
        else:
            logger.info(f"Using default main model: {_model_label(self.main_llm)}")
            model = self.main_llm

        # Log the actual prompt being sent
        model_label = _model_label(model)
        logger.info(f"Sending prompt to {model_label}")

        # Variables for tracking
        result = None
        error_message = None
        llm_response = None  # Store the raw LLM response for usage extraction

        try:
            if output_struct:
                raw_result = model.with_structured_output(
                    schema=output_struct, include_raw=True, method="function_calling"
                ).invoke(prompt)
                llm_response = raw_result.get("raw")
                parsed = raw_result.get("parsed")
                if parsed is None:
                    parsing_error = raw_result.get("parsing_error")
                    logger.warning(f"Structured output parsing failed: {parsing_error}")
                    result = {}
                else:
                    result = dict(parsed)
                logger.info(f"Structured output result: {str(result)[:200]}...")
            else:
                llm_response = model.invoke(prompt)
                result = {"messages": [llm_response]}
                response_content = (
                    str(result.get("messages", [{}])[0])[:200]
                    if result.get("messages")
                    else "No response"
                )
                logger.info(f"LLM response preview: {response_content}...")

        except Exception as e:
            error_message = str(e)
            logger.error(f"Error invoking LLM: {error_message}")
            raise

        finally:
            # Track token usage from provider-reported usage_metadata
            if user_id:
                try:
                    actual_request_type = f"structured_{request_type}" if output_struct else request_type

                    input_tokens = 0
                    output_tokens = 0
                    cached_input_tokens = 0
                    cache_write_tokens = 0

                    # Prefer usage_metadata (standardized across all LangChain providers)
                    if llm_response and getattr(llm_response, "usage_metadata", None):
                        norm = normalize_usage(llm_response.usage_metadata)
                        input_tokens = norm.input_tokens
                        output_tokens = norm.output_tokens
                        cached_input_tokens = norm.cache_read_tokens
                        cache_write_tokens = norm.cache_write_tokens
                        logger.info(
                            f"Provider usage_metadata: {input_tokens} + {output_tokens} tokens"
                            + (f" ({cached_input_tokens} cached)" if cached_input_tokens else "")
                        )

                    # Fallback: response_metadata.token_usage (OpenAI-style)
                    if input_tokens == 0 and output_tokens == 0:
                        if llm_response and hasattr(llm_response, "response_metadata"):
                            usage = llm_response.response_metadata.get("token_usage", {})
                            if not usage:
                                usage = llm_response.response_metadata.get("usage", {})
                            if usage:
                                input_tokens = usage.get("prompt_tokens", 0)
                                output_tokens = usage.get("completion_tokens", 0)
                                logger.info(
                                    f"Provider response_metadata: {input_tokens} + {output_tokens} tokens"
                                )

                    if input_tokens == 0 and output_tokens == 0:
                        logger.warning(f"No provider usage data for {model_label} - tokens will be 0")

                    estimated_cost = LLMUsageTracker.calculate_cost(
                        input_tokens, output_tokens, model_label,
                        provider_mode=self.provider_mode,
                        cached_input_tokens=cached_input_tokens,
                        cache_write_tokens=cache_write_tokens,
                    )
                    response_time_ms = int((time.time() - start_time) * 1000)

                    from chat.backend.agent.utils.llm_usage_tracker import LLMUsage

                    actual_provider = (
                        ModelMapper.detect_provider(model_label)
                        or self.provider_mode
                    )

                    usage_record = LLMUsage(
                        user_id=user_id,
                        session_id=session_id,
                        model_name=model_label,
                        api_provider=actual_provider,
                        request_type=actual_request_type,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        estimated_cost=estimated_cost,
                        response_time_ms=response_time_ms,
                        error_message=error_message,
                        request_metadata={
                            "has_images": has_images,
                            "provider_mode": self.provider_mode,
                        },
                        cache_read_tokens=cached_input_tokens,
                        cache_write_tokens=cache_write_tokens,
                    )

                    success = LLMUsageTracker.store_usage(usage_record)
                    if success:
                        logger.info(
                            f"Tracked usage: {model_label} - {input_tokens}+{output_tokens} tokens - ${estimated_cost:.6f}"
                        )
                    else:
                        logger.warning("Failed to store usage data")

                except Exception as tracking_error:
                    logger.warning(f"Error tracking LLM usage: {tracking_error}")
            else:
                logger.debug("No user_id provided, skipping usage tracking")

        return (
            result if result is not None else {"messages": [], "error": error_message}
        )

    def summarize(self, content: str, model: Optional[str] = None,
                  user_id: Optional[str] = None, session_id: Optional[str] = None) -> str:
        """
        Summarize long content to reduce token usage in LLM context.

        Args:
            content: The content to summarize
            model: Optional model to use for summarization (defaults to ModelConfig.INCIDENT_REPORT_SUMMARIZATION_MODEL)

        Returns:
            Summarized content
        """
        summarization_model = model or ModelConfig.INCIDENT_REPORT_SUMMARIZATION_MODEL

        try:
            # Cap content to fit within the summarization model's context window.
            # Without this, huge tool outputs (e.g. multi-MB log dumps) get embedded
            # verbatim in the prompt and blow past the model's context limit.
            from chat.backend.agent.utils.chat_context_manager import ChatContextManager
            context_limit = ChatContextManager.get_context_limit(summarization_model)
            # Leave room for the prompt template (~200 tokens) and response (~800 tokens)
            max_content_chars = (context_limit - 1000) * 4  # ~4 chars per token
            if len(content) > max_content_chars:
                logger.warning(
                    f"Truncating content from {len(content)} to {max_content_chars} chars "
                    f"for summarization (model limit: {context_limit} tokens)"
                )
                content = content[:max_content_chars] + "\n\n[Content truncated to fit summarization model context window]"

            logger.info(f"Summarizing {len(content)} chars using {summarization_model}")

            summarization_prompt = f"""Please provide a concise summary of the following tool output.
Focus on the key information that would be useful for an AI assistant to understand the result.
Keep the summary under 500 words while preserving important details and structure.

Content to summarize:
{content}

Summary:"""

            # Create an isolated model instance without callbacks or streaming
            # to prevent the summary from being sent to WebSocket/frontend
            isolated_summarizer = create_chat_model(
                summarization_model,
                temperature=0.4,
                streaming=False,
                callbacks=None,
                provider_mode=self.provider_mode,
            )

            if user_id:
                from chat.backend.agent.utils.llm_usage_tracker import tracked_invoke
                response = tracked_invoke(
                    isolated_summarizer,
                    summarization_prompt,
                    user_id=user_id,
                    session_id=session_id,
                    model_name=summarization_model,
                    request_type="tool_output_summarization",
                )
            else:
                response = isolated_summarizer.invoke(summarization_prompt)

            if hasattr(response, "content"):
                # Gemini thinking models return a list of thinking/text blocks
                summary = extract_text_from_content(response.content)
            else:
                summary = str(response)

            logger.info(f"Generated summary ({len(summary)} chars)")
            return summary

        except Exception as e:
            logger.error(f"Error during summarization: {e}")
            truncated = content[:2000] + "... [truncated due to summarization error]"
            return truncated
