"""Internal HTTP callers share one required, byte-exact credential."""
import hmac
import os


def valid_internal_secret(value: str) -> bool:
    return bool(value and value.strip() and len(value.encode("utf-8")) >= 32)


def require_internal_secret() -> str:
    key = os.environ.get("INTERNAL_API_SECRET", "")
    if not valid_internal_secret(key):
        raise RuntimeError("INTERNAL_API_SECRET must contain at least 32 bytes")
    return key


def matches_internal_secret(expected: str, supplied: str) -> bool:
    return bool(valid_internal_secret(expected) and supplied and
                hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8")))
