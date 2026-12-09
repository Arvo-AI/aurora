"""The credential Aurora's own services present to each other."""
import hmac
import os


MISSING_INTERNAL_SECRET = (
    "INTERNAL_API_SECRET is not set. Aurora's services use it to recognise each other, so every "
    "service needs the same value. Generate one with `openssl rand -base64 32`, set it in .env "
    "(Docker Compose) or in secrets.app.INTERNAL_API_SECRET (Helm), and restart. "
    "Only AURORA_ENV=dev starts without it."
)


def valid_internal_secret(value: str) -> bool:
    return bool(value and value.strip())


def internal_secret_optional() -> bool:
    """Only AURORA_ENV=dev runs without the secret, as before. Unset counts as production."""
    return os.environ.get("AURORA_ENV", "production") == "dev"


def require_internal_secret() -> str:
    """The configured secret. Missing is an error everywhere except AURORA_ENV=dev."""
    key = os.environ.get("INTERNAL_API_SECRET", "")
    if valid_internal_secret(key):
        return key
    if internal_secret_optional():
        return ""
    raise RuntimeError(MISSING_INTERNAL_SECRET)


def matches_internal_secret(expected: str, supplied: str) -> bool:
    return bool(valid_internal_secret(expected) and supplied and
                hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8")))
