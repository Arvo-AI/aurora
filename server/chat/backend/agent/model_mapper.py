"""
Model name mapper for converting between OpenRouter format and native provider formats.

This module handles translation of model names between different formats:
- OpenRouter format: "provider/model-name" (e.g., "openai/gpt-5.2")
- Native provider formats: Provider-specific model identifiers

The mapper supports bidirectional translation and automatic provider detection.
"""

from typing import Dict, Optional, Tuple

# Ids that appear three or more times in MODEL_MAPPINGS below — once as the canonical
# key and again as the OpenRouter alias target of their dotted/dashed/vertex variants.
# Named here so the literal is defined in a single place.
_OR_GEMINI_4_NEON = "google/gemini-4-neon"
_NATIVE_GEMINI_4_NEON = "gemini-4-neon"
_OR_GEMINI_4_ARGON = "google/gemini-4-argon"
_NATIVE_GEMINI_4_ARGON = "gemini-4-argon"
_OR_GEMINI_3_8_FLASH = "google/gemini-3.8-flash"
_NATIVE_GEMINI_3_8_FLASH = "gemini-3.8-flash"
_OR_CLAUDE_OPUS_5_5 = "anthropic/claude-opus-5.5"
_OR_CLAUDE_FABLE_5_1 = "anthropic/claude-fable-5.1"

# Model name mappings from OpenRouter format to native provider formats
MODEL_MAPPINGS = {
    "openai/gpt-6-astra": {
        "openrouter": "openai/gpt-6-astra",
        "openai": "gpt-6-astra",
        "provider": "openai",
    },
    "openai/gpt-5.6-sol": {
        "openrouter": "openai/gpt-5.6-sol",
        "openai": "gpt-5.6-sol",
        "provider": "openai",
    },
    "openai/gpt-5.6-terra": {
        "openrouter": "openai/gpt-5.6-terra",
        "openai": "gpt-5.6-terra",
        "provider": "openai",
    },
    "openai/gpt-5.6-luna": {
        "openrouter": "openai/gpt-5.6-luna",
        "openai": "gpt-5.6-luna",
        "provider": "openai",
    },
    "openai/gpt-5.5": {
        "openrouter": "openai/gpt-5.5",
        "requesty": "openai/gpt-5.5",
        "openai": "gpt-5.5",
        "provider": "openai",
    },
    "openai/gpt-5.2": {
        "openrouter": "openai/gpt-5.2",
        "requesty": "openai/gpt-5.2",
        "openai": "gpt-5.2",
        "provider": "openai",
    },
    "anthropic/claude-sonnet-4-5": {
        "openrouter": "anthropic/claude-sonnet-4.5",  # OpenRouter uses dot, not dash
        "requesty": "anthropic/claude-sonnet-4-5",
        "anthropic": "claude-sonnet-4-5",
        "provider": "anthropic",
    },
    # Alias for OpenRouter format (with dot) - maps to same canonical name
    "anthropic/claude-sonnet-4.5": {
        "openrouter": "anthropic/claude-sonnet-4.5",
        "requesty": "anthropic/claude-sonnet-4-5",
        "anthropic": "claude-sonnet-4-5",
        "provider": "anthropic",
    },
    "anthropic/claude-opus-4-5": {
        "openrouter": "anthropic/claude-opus-4.5",  # OpenRouter uses dot, not dash
        "requesty": "anthropic/claude-opus-4-5",
        "anthropic": "claude-opus-4-5",
        "provider": "anthropic",
    },
    # Alias for OpenRouter format (with dot) - maps to same canonical name
    "anthropic/claude-opus-4.5": {
        "openrouter": "anthropic/claude-opus-4.5",
        "requesty": "anthropic/claude-opus-4-5",
        "anthropic": "claude-opus-4-5",
        "provider": "anthropic",
    },
    _OR_GEMINI_4_NEON: {
        "openrouter": _OR_GEMINI_4_NEON,
        "google": _NATIVE_GEMINI_4_NEON,
        "vertex": _NATIVE_GEMINI_4_NEON,
        "provider": "google",
    },
    "vertex/gemini-4-neon": {
        "openrouter": _OR_GEMINI_4_NEON,
        "vertex": _NATIVE_GEMINI_4_NEON,
        "provider": "vertex",
    },
    _OR_GEMINI_4_ARGON: {
        "openrouter": _OR_GEMINI_4_ARGON,
        "google": _NATIVE_GEMINI_4_ARGON,
        "vertex": _NATIVE_GEMINI_4_ARGON,
        "provider": "google",
    },
    "vertex/gemini-4-argon": {
        "openrouter": _OR_GEMINI_4_ARGON,
        "vertex": _NATIVE_GEMINI_4_ARGON,
        "provider": "vertex",
    },
    "google/gemini-3.1-pro-preview": {
        "openrouter": "google/gemini-3.1-pro-preview",
        "requesty": "google/gemini-3.1-pro-preview",
        "google": "gemini-3.1-pro-preview",
        "vertex": "gemini-3.1-pro-preview",
        "provider": "google",
    },
    "vertex/gemini-3.1-pro-preview": {
        "openrouter": "google/gemini-3.1-pro-preview",
        "requesty": "google/gemini-3.1-pro-preview",
        "vertex": "gemini-3.1-pro-preview",
        "provider": "vertex",
    },
    _OR_GEMINI_3_8_FLASH: {
        "openrouter": _OR_GEMINI_3_8_FLASH,
        "google": _NATIVE_GEMINI_3_8_FLASH,
        "vertex": _NATIVE_GEMINI_3_8_FLASH,
        "provider": "google",
    },
    "vertex/gemini-3.8-flash": {
        "openrouter": _OR_GEMINI_3_8_FLASH,
        "vertex": _NATIVE_GEMINI_3_8_FLASH,
        "provider": "vertex",
    },
    "google/gemini-3.6-flash": {
        "openrouter": "google/gemini-3.6-flash",
        "requesty": "google/gemini-3.6-flash",
        "google": "gemini-3.6-flash",
        "vertex": "gemini-3.6-flash",
        "provider": "google",
    },
    "vertex/gemini-3.6-flash": {
        "openrouter": "google/gemini-3.6-flash",
        "requesty": "google/gemini-3.6-flash",
        "vertex": "gemini-3.6-flash",
        "provider": "vertex",
    },
    "google/gemini-3.5-flash-lite": {
        "openrouter": "google/gemini-3.5-flash-lite",
        "requesty": "google/gemini-3.5-flash-lite",
        "google": "gemini-3.5-flash-lite",
        "vertex": "gemini-3.5-flash-lite",
        "provider": "google",
    },
    "vertex/gemini-3.5-flash-lite": {
        "openrouter": "google/gemini-3.5-flash-lite",
        "requesty": "google/gemini-3.5-flash-lite",
        "vertex": "gemini-3.5-flash-lite",
        "provider": "vertex",
    },
    "google/gemini-3.5-flash": {
        "openrouter": "google/gemini-3.5-flash",
        "requesty": "google/gemini-3.5-flash",
        "google": "gemini-3.5-flash",
        "vertex": "gemini-3.5-flash",
        "provider": "google",
    },
    "vertex/gemini-3.5-flash": {
        "openrouter": "google/gemini-3.5-flash",
        "requesty": "google/gemini-3.5-flash",
        "vertex": "gemini-3.5-flash",
        "provider": "vertex",
    },
    "google/gemini-2.5-pro": {
        "openrouter": "google/gemini-2.5-pro",
        "requesty": "google/gemini-2.5-pro",
        "google": "gemini-2.5-pro",
        "vertex": "gemini-2.5-pro",
        "provider": "google",
    },
    "vertex/gemini-2.5-pro": {
        "openrouter": "google/gemini-2.5-pro",
        "requesty": "google/gemini-2.5-pro",
        "vertex": "gemini-2.5-pro",
        "provider": "vertex",
    },
    "google/gemini-2.5-flash": {
        "openrouter": "google/gemini-2.5-flash",
        "requesty": "google/gemini-2.5-flash",
        "google": "gemini-2.5-flash",
        "vertex": "gemini-2.5-flash",
        "provider": "google",
    },
    "vertex/gemini-2.5-flash": {
        "openrouter": "google/gemini-2.5-flash",
        "requesty": "google/gemini-2.5-flash",
        "vertex": "gemini-2.5-flash",
        "provider": "vertex",
    },
    "anthropic/claude-sonnet-4.6": {
        "openrouter": "anthropic/claude-sonnet-4.6",
        "requesty": "anthropic/claude-sonnet-4-6",
        "anthropic": "claude-sonnet-4-6",
        "provider": "anthropic",
    },
    "anthropic/claude-sonnet-4-6": {
        "openrouter": "anthropic/claude-sonnet-4.6",
        "requesty": "anthropic/claude-sonnet-4-6",
        "anthropic": "claude-sonnet-4-6",
        "provider": "anthropic",
    },
    _OR_CLAUDE_OPUS_5_5: {
        "openrouter": _OR_CLAUDE_OPUS_5_5,
        "anthropic": "claude-opus-5-5",
        "provider": "anthropic",
    },
    "anthropic/claude-opus-5-5": {
        "openrouter": _OR_CLAUDE_OPUS_5_5,
        "anthropic": "claude-opus-5-5",
        "provider": "anthropic",
    },
    "anthropic/claude-sonnet-5": {
        "openrouter": "anthropic/claude-sonnet-5",
        "anthropic": "claude-sonnet-5",
        "provider": "anthropic",
    },
    _OR_CLAUDE_FABLE_5_1: {
        "openrouter": _OR_CLAUDE_FABLE_5_1,
        "anthropic": "claude-fable-5-1",
        "provider": "anthropic",
    },
    "anthropic/claude-fable-5-1": {
        "openrouter": _OR_CLAUDE_FABLE_5_1,
        "anthropic": "claude-fable-5-1",
        "provider": "anthropic",
    },
    "anthropic/claude-fable-5": {
        "openrouter": "anthropic/claude-fable-5",
        "anthropic": "claude-fable-5",
        "provider": "anthropic",
    },
    "anthropic/claude-opus-4.7": {
        "openrouter": "anthropic/claude-opus-4.7",
        "requesty": "anthropic/claude-opus-4-7",
        "anthropic": "claude-opus-4-7",
        "provider": "anthropic",
    },
    "anthropic/claude-opus-4.6": {
        "openrouter": "anthropic/claude-opus-4.6",
        "requesty": "anthropic/claude-opus-4-6",
        "anthropic": "claude-opus-4-6",
        "provider": "anthropic",
    },
    "anthropic/claude-opus-4-6": {
        "openrouter": "anthropic/claude-opus-4.6",
        "requesty": "anthropic/claude-opus-4-6",
        "anthropic": "claude-opus-4-6",
        "provider": "anthropic",
    },
    "anthropic/claude-haiku-5.5": {
        "openrouter": "anthropic/claude-haiku-5.5",
        "anthropic": "claude-haiku-5-5",
        "provider": "anthropic",
    },
    "anthropic/claude-haiku-5-5": {
        "openrouter": "anthropic/claude-haiku-5.5",
        "anthropic": "claude-haiku-5-5",
        "provider": "anthropic",
    },
    "anthropic/claude-haiku-4.5": {
        "openrouter": "anthropic/claude-haiku-4.5",
        "requesty": "anthropic/claude-haiku-4-5",
        "anthropic": "claude-haiku-4-5",
        "provider": "anthropic",
    },
    "anthropic/claude-haiku-4-5": {
        "openrouter": "anthropic/claude-haiku-4.5",
        "requesty": "anthropic/claude-haiku-4-5",
        "anthropic": "claude-haiku-4-5",
        "provider": "anthropic",
    },
    "anthropic/claude-3.5-sonnet": {
        "openrouter": "anthropic/claude-3.5-sonnet",
        "anthropic": "claude-3-5-sonnet-20241022",
        "provider": "anthropic",
    },
    "anthropic/claude-3-haiku": {
        "openrouter": "anthropic/claude-3-haiku",
        "anthropic": "claude-3-haiku-20240307",
        "provider": "anthropic",
    },
}

# Reverse mapping: native model name -> OpenRouter format
_NATIVE_TO_OPENROUTER = {}
for or_name, mappings in MODEL_MAPPINGS.items():
    for provider, native_name in mappings.items():
        if provider not in ("openrouter", "requesty", "provider"):
            _NATIVE_TO_OPENROUTER[(provider, native_name)] = or_name


class ModelMapper:
    """Utility class for converting between model name formats."""

    @staticmethod
    def detect_provider(model_name: str) -> Optional[str]:
        """
        Detect which provider a model name belongs to.

        Args:
            model_name: Model name in any format

        Returns:
            Provider name ('openai', 'anthropic', 'google', 'openrouter') or None
        """
        # Check if it's in OpenRouter format (provider/model)
        if "/" in model_name:
            provider_prefix = model_name.split("/")[0]
            known_providers = {"openai", "anthropic", "google", "vertex", "ollama", "bedrock"}
            if provider_prefix in known_providers:
                return provider_prefix
            return "openrouter"

        # Check native format mappings
        for mappings in MODEL_MAPPINGS.values():
            if model_name in [
                mappings.get("openai"),
                mappings.get("anthropic"),
                mappings.get("google"),
            ]:
                return mappings.get("provider")

        # Default to OpenRouter for unknown models
        return "openrouter"

    @staticmethod
    def get_native_name(model_name: str, target_provider: str) -> str:
        """
        Convert a model name to the target provider's native format.

        Args:
            model_name: Model name in any format (OpenRouter or native)
            target_provider: Target provider ('openai', 'anthropic', 'google', 'openrouter')

        Returns:
            Model name in the target provider's native format

        Examples:
            >>> ModelMapper.get_native_name('openai/gpt-5.2', 'openai')
            'gpt-5.2'
            >>> ModelMapper.get_native_name('gpt-5.2', 'openrouter')
            'openai/gpt-5.2'
        """
        # If it's already in OpenRouter format and we have a mapping
        if model_name in MODEL_MAPPINGS:
            mapping = MODEL_MAPPINGS[model_name]
            return mapping.get(target_provider, model_name)

        # Try reverse lookup (native -> OpenRouter -> target)
        source_provider = ModelMapper.detect_provider(model_name)
        if source_provider:
            or_name = _NATIVE_TO_OPENROUTER.get((source_provider, model_name))
            if or_name and or_name in MODEL_MAPPINGS:
                return MODEL_MAPPINGS[or_name].get(target_provider, model_name)

        # Dynamic fallback: if model has provider/ prefix matching target, strip prefix
        if "/" in model_name:
            prefix, name = model_name.split("/", 1)
            if prefix == target_provider:
                return name

        # If no mapping found, return as-is (passthrough)
        return model_name

    @staticmethod
    def get_openrouter_name(model_name: str) -> str:
        """
        Convert a native model name to OpenRouter format.

        Args:
            model_name: Native model name

        Returns:
            Model name in OpenRouter format (provider/model)
        """
        if "/" in model_name:
            # Already in OpenRouter format
            return model_name

        # Reverse lookup
        provider = ModelMapper.detect_provider(model_name)
        if provider:
            or_name = _NATIVE_TO_OPENROUTER.get((provider, model_name))
            if or_name:
                return or_name

        # If no mapping found, return as-is
        return model_name

    @staticmethod
    def split_provider_model(model_name: str) -> Tuple[Optional[str], str]:
        """
        Split a model name into provider and model parts.

        Args:
            model_name: Model name in OpenRouter format or native format

        Returns:
            Tuple of (provider, model_name_without_provider)

        Examples:
            >>> ModelMapper.split_provider_model('openai/gpt-5.2')
            ('openai', 'gpt-5.2')
            >>> ModelMapper.split_provider_model('gpt-5.2')
            ('openai', 'gpt-5.2')  # Detected via mapping
        """
        if "/" in model_name:
            parts = model_name.split("/", 1)
            return parts[0], parts[1]

        # Try to detect provider from native name
        provider = ModelMapper.detect_provider(model_name)
        return provider, model_name

    @staticmethod
    def is_model_supported_by_provider(model_name: str, provider: str) -> bool:
        """
        Check if a model is supported by a specific provider.

        Args:
            model_name: Model name in any format
            provider: Provider name to check

        Returns:
            True if the provider supports this model
        """
        detected_provider = ModelMapper.detect_provider(model_name)
        if detected_provider == provider:
            return True

        # Also check if there's a mapping available
        or_name = (
            model_name
            if "/" in model_name
            else ModelMapper.get_openrouter_name(model_name)
        )
        if or_name in MODEL_MAPPINGS:
            return provider in MODEL_MAPPINGS[or_name]

        return False

    @staticmethod
    def get_supported_models_for_provider(provider: str) -> list[str]:
        """
        Get list of models supported by a provider in OpenRouter format.

        Args:
            provider: Provider name

        Returns:
            List of model names in OpenRouter format
        """
        supported = []
        for or_name, mappings in MODEL_MAPPINGS.items():
            if provider in mappings or mappings.get("provider") == provider:
                supported.append(or_name)
        return supported
