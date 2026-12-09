"""Internal HTTP callers share one required, byte-exact credential."""
import hmac
import os


MISSING_INTERNAL_SECRET = (
    "INTERNAL_API_SECRET is missing or shorter than 32 bytes. Aurora's services use it to recognise "
    "each other, so every service needs the same value. Generate one with `openssl rand -base64 32`, "
    "set it in .env (Docker Compose) or in secrets.app.INTERNAL_API_SECRET (Helm), and restart."
)


def valid_internal_secret(value: str) -> bool:
    return bool(value and value.strip() and len(value.encode("utf-8")) >= 32)


def require_internal_secret() -> str:
    key = os.environ.get("INTERNAL_API_SECRET", "")
    if not valid_internal_secret(key):
        raise RuntimeError(MISSING_INTERNAL_SECRET)
    return key


def matches_internal_secret(expected: str, supplied: str) -> bool:
    return bool(valid_internal_secret(expected) and supplied and
                hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8")))
