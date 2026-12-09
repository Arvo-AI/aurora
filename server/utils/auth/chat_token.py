"""Verify the signature, lifetime and audience of a chat handshake token."""
import os

import jwt

# What chat tokens were signed with before CHAT_WS_SIGNING_KEY existed.
_DERIVED_KEY_LABEL = "aurora:ws-token-signing"


def chat_signing_key() -> str:
    """The key chat handshake tokens are signed with.

    CHAT_WS_SIGNING_KEY when it is set: it must be at least 32 bytes and must not be the internal
    secret. An install that has not set one keeps the key it had before the setting existed, which
    is derived from INTERNAL_API_SECRET. Empty when neither is set (AURORA_ENV=dev only): no chat
    token validates then.
    """
    key = os.environ.get("CHAT_WS_SIGNING_KEY", "")
    internal = os.environ.get("INTERNAL_API_SECRET", "")
    if not key.strip():
        return internal + _DERIVED_KEY_LABEL if internal.strip() else ""
    if len(key.encode()) < 32 or key == internal:
        raise RuntimeError(
            "CHAT_WS_SIGNING_KEY must be at least 32 bytes and different from INTERNAL_API_SECRET. "
            "Leave it empty to keep the key derived from INTERNAL_API_SECRET."
        )
    return key


def decode_ws_token(token: str, signing_key: str) -> dict:
    if not signing_key:
        raise jwt.InvalidTokenError("No chat signing key is configured")
    return jwt.decode(
        token,
        signing_key,
        algorithms=["HS256"],
        audience="chatbot-ws",
        options={"require": ["exp", "iat", "aud", "jti", "userId", "orgId"]},
    )
