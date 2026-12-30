"""What the optional access tokens of the webhook alert sources share.

Alerts need only the webhook secret. A source whose platform can also be read
during an investigation (Vercel, Railway) keeps an access token in the same
stored connection, under its own keys. Saving or removing it rewrites the
connection with the secret as it was, under the lock every change to the
connection takes, and leaves the "verified" mark alone, so it cannot disturb
alerts.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Optional, Tuple

from services.alert_sources import connection
from services.alert_sources.connection import Response, WebhookSource

logger = logging.getLogger(__name__)

_MAX_TOKEN_LENGTH = 512


def clean_token(value: Any, source: WebhookSource) -> Tuple[str, Optional[Response]]:
    """The token as typed, trimmed, or the answer to give when it cannot be one."""
    token = value.strip() if isinstance(value, str) else ""
    if not token:
        return "", ({"error": "Enter the access token."}, 400)
    if len(token) > _MAX_TOKEN_LENGTH or not token.isascii() or not token.isprintable() or " " in token:
        return "", ({"error": (
            f"That is not a {source.display_name} access token: it is too long, "
            "or has spaces or other characters a token cannot have."
        )}, 400)
    return token, None


def rewrite(
    user_id: str,
    source: WebhookSource,
    changes: Dict[str, Any],
    investigation: Callable[[str, Optional[Dict[str, Any]]], Dict[str, Any]],
) -> Response:
    """Store the connection with *changes* applied and everything else as it was.
    A change to None removes the key."""
    return connection.locked(user_id, source, lambda: _rewrite(user_id, source, changes, investigation))


def _rewrite(
    user_id: str,
    source: WebhookSource,
    changes: Dict[str, Any],
    investigation: Callable[[str, Optional[Dict[str, Any]]], Dict[str, Any]],
) -> Response:
    try:
        creds = dict(connection.stored(user_id, source) or {})
    except connection.StoreUnavailable:
        return connection.unavailable(source)
    if not connection.secret_of(creds) and any(value is not None for value in changes.values()):
        # The page offers a token only once alerts are set up. A save that
        # arrives without a secret began before a disconnect, which it must
        # not undo by storing a token nothing shows.
        return {"error": f"{source.display_name} alerts are not set up, so the token was not saved."}, 409
    for key, value in changes.items():
        if value is None:
            creds.pop(key, None)
        else:
            creds[key] = value
    if not creds:
        # Only a token was stored, and it is being removed: nothing is left to keep.
        return connection.delete(user_id, source)
    try:
        # Not connection._save: the webhook secret is unchanged, so the
        # connection stays verified.
        connection._store(user_id, source, creds)
    except Exception:
        logger.exception("[%s] Could not store the access token change", source.provider)
        return {"error": "Failed to save the change"}, 500
    return {"success": True, "investigation": investigation(user_id, creds)}, 200

