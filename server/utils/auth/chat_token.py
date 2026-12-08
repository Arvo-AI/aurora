"""Verify the signature, lifetime and audience of a chat handshake token."""
import os

import jwt


def chat_signing_key() -> str:
    key = os.environ.get("CHAT_WS_SIGNING_KEY", "")
    if len(key.encode()) < 32 or key == os.environ.get("INTERNAL_API_SECRET"):
        raise RuntimeError("An independent CHAT_WS_SIGNING_KEY of at least 32 bytes is required")
    return key


def decode_ws_token(token: str, signing_key: str) -> dict:
    return jwt.decode(
        token,
        signing_key,
        algorithms=["HS256"],
        audience="chatbot-ws",
        options={"require": ["exp", "iat", "aud", "jti", "userId", "orgId"]},
    )
