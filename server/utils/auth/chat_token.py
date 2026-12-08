"""Verify the signature, lifetime and audience of a chat handshake token."""
import jwt


def decode_ws_token(token: str, internal_secret: str) -> dict:
    return jwt.decode(
        token,
        internal_secret + "aurora:ws-token-signing",
        algorithms=["HS256"],
        audience="chatbot-ws",
        options={"require": ["exp", "aud"]},
    )
