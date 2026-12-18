"""Shared secrets for inbound webhooks that the sending platform cannot sign.

A webhook with nothing to check accepts an alert from anyone who learns its
URL. Where the platform signs its requests, verify the signature
(`webhook_signature.py`). Where it cannot, Aurora mints a secret at connect
time, the user gives it to the platform, and every request has to carry it.

Free of Flask so it can be unit tested and used from any route.
"""

import base64
import hmac
import secrets as pysecrets
from typing import List, Optional

WEBHOOK_SECRET_HEADER = "X-Aurora-Webhook-Secret"


def new_webhook_secret() -> str:
    return pysecrets.token_urlsafe(32)


def bearer_token(authorization: Optional[str]) -> Optional[str]:
    """The token of an `Authorization: Bearer ...` header, or None."""
    if authorization and authorization[:7].lower() == "bearer ":
        return authorization[7:].strip() or None
    return None


def basic_password(authorization: Optional[str]) -> Optional[str]:
    """The password of an `Authorization: Basic ...` header, or None.

    The user name is ignored: platforms that only offer basic auth make the
    user type one, and it identifies nothing.
    """
    if not authorization or authorization[:6].lower() != "basic ":
        return None
    try:
        decoded = base64.b64decode(authorization[6:].strip(), validate=True).decode("utf-8")
    except ValueError:  # bad base64 (binascii.Error) and bad UTF-8 are both ValueErrors
        return None
    _, separator, password = decoded.partition(":")
    return password if separator and password else None


def _matches_any(stored: Optional[str], candidates: List[Optional[str]]) -> bool:
    if not stored:
        return False
    expected = stored.encode("utf-8")
    # Every candidate is compared, so the time taken does not say which matched.
    matched = False
    for candidate in candidates:
        if candidate and hmac.compare_digest(expected, candidate.encode("utf-8")):
            matched = True
    return matched


def secret_matches(stored: Optional[str], header_value: Optional[str], authorization: Optional[str]) -> bool:
    """Constant-time check of a shared secret sent in the
    X-Aurora-Webhook-Secret header or as a bearer token."""
    return _matches_any(stored, [header_value.strip() if header_value else None, bearer_token(authorization)])


def basic_auth_matches(stored: Optional[str], authorization: Optional[str]) -> bool:
    """Constant-time check of a shared secret sent as a basic-auth password."""
    return _matches_any(stored, [basic_password(authorization)])
