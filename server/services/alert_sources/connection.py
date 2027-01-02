"""Connecting a webhook alert source: the secret, the URL, and the request body.

A source here has no API credentials. Every delivery is checked against a
secret: one Aurora mints and the user gives to the platform, or, for a
platform that signs its requests, the platform's own signing secret that the
user pastes in.

A stored secret alone is not "connected": nothing shows yet that the platform
was set up, or that the pasted secret is the right one. The connection is
waiting until the first request that passes the secret check, and that moment
is recorded in ``user_tokens.verified_at``. It is kept apart from the stored
credentials on purpose: a delivery arriving during a rotation must not be able
to write the old secret back. A new secret has proved nothing, so rotating or
replacing it puts the connection back to waiting.

While waiting, the time of the last request that failed the check is kept too
(``rejected_at``), so the setup page can say "a request came and its secret was
wrong" where it would otherwise wait in silence.

The route files stay thin and explicit (each route is decorated where it is
defined, which is what the RBAC test reads); what they do is here.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

from utils.web.webhook_secrets import new_webhook_secret

logger = logging.getLogger(__name__)

# A delivery larger than this is not an alert. Checked before the body is read
# into memory or parsed.
MAX_BODY_BYTES = 1024 * 1024

# A user id is a UUID. Anything else is refused before a lookup is made for it.
_USER_ID_RE = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_MAX_SECRET_LENGTH = 512

Response = Tuple[Dict[str, Any], int]


class StoreUnavailable(Exception):
    """The stored connection could not be read. Not the same as "not connected"."""


@dataclass(frozen=True)
class WebhookSource:
    provider: str
    display_name: str
    # True when the platform signs each request with a secret of its own, which
    # the user copies into Aurora. False when Aurora mints the secret.
    platform_signs: bool = False


def valid_user_id(user_id: Optional[str]) -> bool:
    return bool(user_id) and bool(_USER_ID_RE.fullmatch(user_id))


def stored(user_id: str, source: WebhookSource) -> Optional[Dict[str, Any]]:
    """The source's stored connection, or None when there is none.

    Raises StoreUnavailable when the secret store cannot be read. Treating that
    as "not connected" would refuse a real alert with an answer the platform
    does not retry, and would let connect() replace a secret that is in use.
    """
    from utils.auth.token_management import get_token_data

    try:
        return get_token_data(user_id, source.provider, raise_on_error=True) or None
    except Exception as exc:
        logger.exception("[%s] Could not read the stored connection", source.provider)
        raise StoreUnavailable(source.provider) from exc


def unavailable(source: WebhookSource) -> Response:
    """The answer when the store cannot be read: a platform retries a 503."""
    return {"error": f"{source.display_name} is temporarily unavailable"}, 503


def secret_of(creds: Optional[Dict[str, Any]]) -> Optional[str]:
    return (creds or {}).get("webhook_secret") or None


def _verification(user_id: str, provider: str, statement: str):
    """Run one statement on the provider's connection row; (rows changed, first row)."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        org_id = set_rls_context(cursor, conn, user_id, log_prefix=f"[{provider}]")
        if not org_id:
            return 0, None
        cursor.execute(statement, (org_id, provider))
        row = cursor.fetchone() if cursor.description else None
        changed = cursor.rowcount
        conn.commit()
        return changed, row


_ROW = "WHERE org_id = %s AND provider = %s"
_WAITING = _ROW + " AND verified_at IS NULL"
_READ_VERIFIED = "SELECT verified_at, rejected_at FROM user_tokens " + _ROW
# Only the first verified delivery writes; every later one changes no row.
_SET_VERIFIED = "UPDATE user_tokens SET verified_at = CURRENT_TIMESTAMP, rejected_at = NULL " + _WAITING
_CLEAR_VERIFIED = "UPDATE user_tokens SET verified_at = NULL, rejected_at = NULL " + _ROW
# Only while waiting, and at most one write a minute: the caller is not
# authenticated, so what it can make the database do has to be bounded.
_SET_REJECTED = (
    "UPDATE user_tokens SET rejected_at = CURRENT_TIMESTAMP " + _WAITING
    + " AND (rejected_at IS NULL OR rejected_at < CURRENT_TIMESTAMP - INTERVAL '1 minute')"
)


def is_verified(user_id: str, provider: str) -> bool:
    """Whether a request has passed the check against the secret now stored. Raises on a database failure."""
    _, row = _verification(user_id, provider, _READ_VERIFIED)
    return bool(row and row[0])


def mark_verified(user_id: str, source: WebhookSource, secret: str) -> None:
    """Record that a request passed the check against *secret*. Never raises:
    the delivery was genuine and is accepted whether or not this is saved."""
    try:
        changed, _ = _verification(user_id, source.provider, _SET_VERIFIED)
        # A request checked against the old secret can finish after a rotation
        # cleared the mark, and would then vouch for a secret nothing has used.
        # Only the delivery that wrote the mark pays for this second read.
        if changed and not _still_stored(user_id, source, secret):
            _verification(user_id, source.provider, _CLEAR_VERIFIED)
    except Exception:
        logger.warning("[%s] Could not record the first verified delivery", source.provider, exc_info=True)


def _still_stored(user_id: str, source: WebhookSource, secret: str) -> bool:
    """Whether *secret* is the one stored now. An unreadable store counts as no:
    waiting until the next delivery is the safe side of not knowing."""
    try:
        return secret_of(stored(user_id, source)) == secret
    except StoreUnavailable:
        return False


def note_rejected(user_id: str, source: WebhookSource) -> None:
    """Record that a request failed the secret check, for the setup page to
    show while it waits. Never raises, and says nothing to the caller."""
    try:
        _verification(user_id, source.provider, _SET_REJECTED)
    except Exception:
        logger.warning("[%s] Could not record a rejected delivery", source.provider, exc_info=True)


def _state(user_id: str, source: WebhookSource, creds: Dict[str, Any]) -> Dict[str, Any]:
    _, row = _verification(user_id, source.provider, _READ_VERIFIED)
    verified_at, rejected_at = row or (None, None)
    state = {"connected": bool(verified_at), "pending": not verified_at, "connectedAt": creds.get("connected_at")}
    if verified_at:
        state["verifiedAt"] = verified_at.isoformat()
    elif rejected_at:
        state["rejectedAt"] = rejected_at.isoformat()
    return state


def status(
    user_id: str, source: WebhookSource,
    investigation: Optional[Callable[[str, Optional[Dict[str, Any]]], Dict[str, Any]]] = None,
) -> Response:
    """Whether alerts arrive and, when the source can say, whether Aurora can
    investigate them: receiving an alert and being able to look into it are
    two things, and the page shows both."""
    try:
        creds = stored(user_id, source)
        if secret_of(creds):
            # Whose access an alert is investigated with: the page names them.
            state = {**_state(user_id, source, creds), **_owner_names(user_id, source)}
        else:
            state = {"connected": False, "pending": False}
        if investigation:
            state["investigation"] = investigation(user_id, creds)
        return state, 200
    except StoreUnavailable:
        return unavailable(source)
    except Exception:
        logger.exception("[%s] Could not read whether the connection is verified", source.provider)
        return unavailable(source)


# The member who connected the source, while they are still in its organization.
_OWNER_SQL = """
    SELECT t.user_id, COALESCE(NULLIF(u.name, ''), u.email) FROM user_tokens t
    JOIN users u ON u.id = t.user_id AND u.org_id = t.org_id
    WHERE t.org_id = %s AND t.provider = %s
    ORDER BY t.timestamp DESC LIMIT 1
"""


def owner(user_id: str, source: WebhookSource) -> str:
    """Who a delivery is investigated as: the admin who connected the source or
    last changed its secret.

    The connection and its secret are the organization's, so a webhook URL
    naming any member passes the secret check; the id in the URL only finds
    the organization, and is never the answer. An owner who has moved to
    another organization is not either: the delivery would be filed there.
    Leaving reassigns their connections to an admin (services/connectors/
    ownership.py), so until then the delivery is refused with
    StoreUnavailable, which the platform retries.
    """
    try:
        row = _owner_row(user_id, source)
    except Exception as exc:
        logger.exception("[%s] Could not read who owns the connection", source.provider)
        raise StoreUnavailable(source.provider) from exc
    if row:
        return str(row[0])
    logger.warning("[%s] The connection has no owner in its organization", source.provider)
    raise StoreUnavailable(source.provider)


def _owner_names(user_id: str, source: WebhookSource) -> Dict[str, Any]:
    """For the setup page: the owner's name, and whether the reader is the owner.
    The name is None when it cannot be read."""
    try:
        row = _owner_row(user_id, source)
    except Exception:
        logger.warning("[%s] Could not read who owns the connection", source.provider, exc_info=True)
        row = None
    return {"connectedBy": str(row[1]) if row else None, "connectedByYou": bool(row) and row[0] == user_id}


def _owner_row(user_id: str, source: WebhookSource):
    """(owner id, owner name) of the user's organization's connection, or None. Raises on a database failure."""
    from utils.auth.stateless_auth import get_org_id_for_user, set_rls_context
    from utils.db.connection_pool import db_pool

    org_id = get_org_id_for_user(user_id, fresh=True)
    if not org_id:
        return None
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix=f"[{source.provider}:owner]")
        cursor.execute(_OWNER_SQL, (org_id, source.provider))
        return cursor.fetchone()


def webhook_url(base_url: str, source: WebhookSource, user_id: str) -> str:
    return f"{base_url.rstrip('/')}/{source.provider}/webhook/{user_id}"


_LOCK_TTL_SECONDS = 30
_LOCK_WAIT_SECONDS = 10


class Busy(Exception):
    """Another change to the same connection held the lock for too long."""


class LockUnavailable(Exception):
    """The lock cannot be taken: Redis is down, or the user's organization cannot be read."""


@contextmanager
def exclusive(user_id: str, source: WebhookSource):
    """One change to the source's stored connection at a time, in any process.

    Every change reads the stored connection and writes it back whole, so two
    at once would put back what the other had just replaced: the old secret
    after a rotation, or a token after its removal. A Redis lock, like the
    RabbitMQ broker list's, so a change waiting for it holds no database
    connection. Raises Busy when it cannot be had in time, and LockUnavailable
    when it cannot be taken at all: a change made without it is the one it
    exists to stop. Keyed by organization, since the connection is the org's.
    Not re-entrant.
    """
    from utils.auth.stateless_auth import get_org_id_for_user
    from utils.cache.redis_client import get_redis_client

    org_id = get_org_id_for_user(user_id, fresh=True)
    client = get_redis_client() if org_id else None
    if client is None:
        # Redis also runs Celery, so alerts are down as well; every user has an org.
        logger.warning("[%s] Connection not changed: its lock is unavailable", source.provider)
        raise LockUnavailable(source.provider)
    lock = client.lock(
        f"alert_source:{org_id}:{source.provider}:connection",
        timeout=_LOCK_TTL_SECONDS, blocking_timeout=_LOCK_WAIT_SECONDS,
    )
    if not lock.acquire():
        raise Busy(source.provider)
    try:
        yield
    finally:
        try:
            lock.release()
        except Exception:
            # Expired under a slow write: the next change already owns it.
            logger.warning("[%s] The connection lock was already released", source.provider)


def locked(user_id: str, source: WebhookSource, change: Callable[[], Response]) -> Response:
    """*change*'s answer, run under exclusive(); a 409 when another change holds it."""
    try:
        with exclusive(user_id, source):
            return change()
    except Busy:
        return {"error": f"Another change to {source.display_name} is in progress. Try again."}, 409
    except LockUnavailable:
        return unavailable(source)


def _store(user_id: str, source: WebhookSource, creds: Dict[str, Any], *, owner: bool = False) -> None:
    """*owner*: alerts are investigated as *user_id* from now on. Only the admin
    who sets up or changes the secret becomes the owner; saving the access token
    does not change it."""
    from utils.auth.token_management import store_tokens_in_db

    # Nothing to discover behind a webhook, so no prediscovery run.
    store_tokens_in_db(user_id, creds, source.provider, schedule_prediscovery=False, take_ownership=owner)


def _save(user_id: str, source: WebhookSource, creds: Dict[str, Any]) -> bool:
    """Store a connection whose secret is new. Nothing has been checked against
    it yet, so the connection is waiting again.

    The mark is cleared before the secret is stored, so a failure to clear
    changes nothing: the other order could keep "connected" beside a secret no
    request has used. (If the store then fails, the old secret still works and
    the next delivery sets the mark again.) It is cleared once more afterwards,
    because a delivery checked against the old secret can set it in between.
    """
    try:
        _verification(user_id, source.provider, _CLEAR_VERIFIED)
        _store(user_id, source, creds, owner=True)
    except Exception:
        logger.exception("[%s] Could not store the connection", source.provider)
        return False
    try:
        _verification(user_id, source.provider, _CLEAR_VERIFIED)
    except Exception:
        # The secret is stored and the user needs it either way.
        logger.exception("[%s] Could not reset the connection to waiting", source.provider)
    return True


def connect(user_id: str, source: WebhookSource, signing_secret: Any = None) -> Response:
    """Store the secret, or keep the one that exists. The connection is then
    waiting: it is connected once a request has passed the check against it.

    Connecting again never replaces a minted secret: the platform is already
    sending it, and a second click must not break alerts. Rotation is its own
    action. A platform's signing secret is replaced, because pasting a new one
    is how the user tells Aurora it changed.
    """
    return locked(user_id, source, lambda: _connect(user_id, source, signing_secret))


def _connect(user_id: str, source: WebhookSource, signing_secret: Any) -> Response:
    try:
        creds = dict(stored(user_id, source) or {})
    except StoreUnavailable:
        return unavailable(source)
    unchanged = bool(creds.get("webhook_secret"))
    if source.platform_signs:
        secret = signing_secret.strip() if isinstance(signing_secret, str) else ""
        if not secret or len(secret) > _MAX_SECRET_LENGTH:
            return {"error": "signingSecret is required"}, 400
        unchanged = creds.get("webhook_secret") == secret
        creds["webhook_secret"] = secret
    elif not unchanged:
        creds["webhook_secret"] = new_webhook_secret()
    if unchanged:
        # Nothing to change, so nothing is written: a write here could land
        # after a rotation and put the old secret back.
        try:
            return {"success": True, **_state(user_id, source, creds)}, 200
        except Exception:
            logger.exception("[%s] Could not read whether the connection is verified", source.provider)
            return unavailable(source)
    creds.setdefault("connected_at", datetime.now(timezone.utc).isoformat())
    if not _save(user_id, source, creds):
        return {"error": f"Failed to connect {source.display_name}"}, 500
    logger.info("[%s] Secret stored; waiting for the first delivery", source.provider)
    return {"success": True, "connected": False, "pending": True, "connectedAt": creds["connected_at"]}, 200


def rotate(user_id: str, source: WebhookSource) -> Response:
    """Issue a new minted secret; the old one stops working immediately."""
    return locked(user_id, source, lambda: _rotate(user_id, source))


def _rotate(user_id: str, source: WebhookSource) -> Response:
    try:
        creds = stored(user_id, source)
    except StoreUnavailable:
        return unavailable(source)
    if not secret_of(creds):
        return {"error": f"{source.display_name} is not connected"}, 400
    if source.platform_signs:
        return {"error": f"{source.display_name} issues this secret; paste the new one to replace it"}, 400
    creds = {**creds, "webhook_secret": new_webhook_secret()}
    if not _save(user_id, source, creds):
        return {"error": "Failed to rotate the webhook secret"}, 500
    logger.info("[%s] Webhook secret rotated", source.provider)
    return {"success": True, "webhookSecret": creds["webhook_secret"]}, 200


def disconnect(user_id: str, source: WebhookSource) -> Response:
    return locked(user_id, source, lambda: delete(user_id, source))


def delete(user_id: str, source: WebhookSource) -> Response:
    """disconnect() for a caller that already holds the lock."""
    from utils.secrets.secret_ref_utils import delete_user_secret

    try:
        success, _ = delete_user_secret(user_id, source.provider)
    except Exception:
        logger.exception("[%s] Could not delete the connection", source.provider)
        success = False
    if not success:
        return {"error": f"Failed to disconnect {source.display_name}"}, 500
    logger.info("[%s] Disconnected", source.provider)
    return {"success": True}, 200


def read_body(content_length: Optional[int], stream) -> Optional[bytes]:
    """The raw request body, or None when it is larger than an alert can be.

    The declared length is checked first so an oversized body is never read.
    A body with no declared length (chunked) is read up to one byte past the
    limit and no further, so its sender cannot make the server hold more.
    """
    if content_length is not None and content_length > MAX_BODY_BYTES:
        return None
    body = stream.read(MAX_BODY_BYTES + 1)
    return body if len(body) <= MAX_BODY_BYTES else None


def receive(
    user_id: str, source: WebhookSource, content_length: Optional[int], stream,
) -> Tuple[bytes, Optional[str], Optional[Response]]:
    """A delivery's raw body and the secret that should have signed it, or the
    response that refuses it. The caller still has to check the signature."""
    if not valid_user_id(user_id):
        return b"", None, ({"error": "user_id is required"}, 400)
    raw = read_body(content_length, stream)
    if raw is None:
        return b"", None, ({"error": "Payload too large"}, 413)
    try:
        return raw, secret_of(stored(user_id, source)), None
    except StoreUnavailable:
        # 503, not 401: the platform retries, and the alert is not lost.
        return b"", None, (unavailable(source)[0], 503)


def _no_constants(name: str):
    raise ValueError(f"{name} is not JSON")


def json_object(raw: bytes) -> Optional[Dict[str, Any]]:
    """*raw* as a JSON object, or None. Parsed from the bytes themselves, so the
    request's Content-Type does not matter and what was verified is what is read.

    The literals NaN and Infinity are refused: they are not JSON.
    """
    try:
        payload = json.loads(raw, parse_constant=_no_constants)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None
