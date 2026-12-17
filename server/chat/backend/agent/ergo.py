"""Amazon Ergo identifiers shared by routing, the picker and usage tracking."""

ERGO_OPENROUTER_ID = "amazon/ergo-1.0"
ERGO_US_PROFILE = "us.amazon.ergo-1.0"
ERGO_GLOBAL_PROFILE = "global.amazon.ergo-1.0"
ERGO_PROFILES = (ERGO_US_PROFILE, ERGO_GLOBAL_PROFILE)
# Includes the model's reasoning tokens; smaller explicit caller limits still win.
ERGO_DEFAULT_MAX_TOKENS = 8192

# Source regions from the Bedrock Ergo model card. There is no EU or in-region profile.
_US_SOURCES = {"us-east-1", "us-east-2", "us-west-1", "us-west-2"}
_GLOBAL_SOURCES = _US_SOURCES | {
    "af-south-1", "ap-east-2", "ap-northeast-1", "ap-northeast-2", "ap-northeast-3",
    "ap-south-1", "ap-south-2", "ap-southeast-1", "ap-southeast-2", "ap-southeast-3",
    "ap-southeast-4", "ap-southeast-5", "ap-southeast-6", "ap-southeast-7",
    "ca-central-1", "ca-west-1", "eu-central-1", "eu-central-2", "eu-north-1",
    "eu-south-1", "eu-south-2", "eu-west-1", "eu-west-2", "eu-west-3",
    "il-central-1", "mx-central-1", "sa-east-1",
}


def ergo_catalog_id(model: str) -> str:
    """LangChain reports a native profile id; Aurora's catalog includes the provider."""
    return f"bedrock/{model}" if model in ERGO_PROFILES else model


class ErgoImageInputError(ValueError):
    # Safe to show in chat: no prompt, image URL, or provider error in this message.
    user_message = "Amazon Ergo accepts text only. Select a vision-capable model for this conversation, or start a text-only chat."


def validate_image_model(model: str) -> None:
    if model == ERGO_OPENROUTER_ID or model.removeprefix("bedrock/") in ERGO_PROFILES:
        raise ErgoImageInputError(ErgoImageInputError.user_message)


def ergo_profile_for_region(region: str | None, client_region: str | None) -> str | None:
    """Offer Global only when the operator explicitly selects global routing."""
    if (region or "").lower() == "global" and client_region in _GLOBAL_SOURCES:
        return ERGO_GLOBAL_PROFILE
    if region in _US_SOURCES:
        return ERGO_US_PROFILE
    return None
