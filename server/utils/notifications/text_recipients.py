"""Who may be texted, and who a text came from.

rca_notification_phones is not row-level-security protected (an inbound text
carries only a phone number), so every query here states its own scope.

A number counts only while the person who added it is still a member of the
organization: removing someone from Aurora also ends their texts and their
ability to ask Aurora questions by text.
"""

import logging
from datetime import datetime
from typing import Dict, List, Optional

from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)

_MEMBER_JOIN = "JOIN users u ON u.id = p.user_id AND u.org_id = p.org_id"


def find_sender(phone: str) -> Optional[Dict]:
    """The row for *phone* whatever its state, or None. Used for inbound texts."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT p.id, p.org_id, p.user_id, p.is_verified, p.is_enabled, "
                "       p.verification_code, p.verification_code_expires_at "
                "FROM rca_notification_phones p " + _MEMBER_JOIN + " WHERE p.phone = %s",
                (phone,),
            )
            row = cursor.fetchone()
    except Exception:
        logger.exception("[Text] Could not look up a sender")
        return None
    if not row:
        return None
    return {
        "id": row[0], "org_id": row[1], "user_id": row[2],
        "is_verified": bool(row[3]), "is_enabled": row[4] is not False,
        "code": row[5], "code_expires_at": row[6],
    }


def org_recipients(org_id: str) -> List[str]:
    """Confirmed, switched-on numbers of current members of *org_id*."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT p.phone FROM rca_notification_phones p " + _MEMBER_JOIN + " "
                "WHERE p.org_id = %s AND p.is_verified = TRUE AND p.is_enabled = TRUE "
                "ORDER BY p.verified_at ASC",
                (org_id,),
            )
            return [row[0] for row in cursor.fetchall()]
    except Exception:
        logger.exception("[Text] Could not fetch text recipients")
        return []


def confirmed_count(org_id: str) -> int:
    """How many numbers current members of *org_id* have confirmed, switched on or not."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) FROM rca_notification_phones p " + _MEMBER_JOIN + " "
                "WHERE p.org_id = %s AND p.is_verified = TRUE",
                (org_id,),
            )
            return int(cursor.fetchone()[0])
    except Exception:
        logger.exception("[Text] Could not count confirmed numbers")
        return 0


def is_reachable(phone: str) -> bool:
    """Whether *phone* is confirmed, switched on and its owner still a member."""
    sender = find_sender(phone)
    return bool(sender and sender["is_verified"] and sender["is_enabled"])


def confirm(phone_id: int) -> bool:
    """Mark a number confirmed. True when it was waiting."""
    return _update(
        "UPDATE rca_notification_phones SET is_verified = TRUE, is_enabled = TRUE, verified_at = %s, "
        "verification_code = NULL, verification_code_expires_at = NULL "
        "WHERE id = %s AND is_verified = FALSE",
        (datetime.now(), phone_id),
    )


def _update(sql: str, params: tuple) -> bool:
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            changed = cursor.rowcount > 0
            conn.commit()
            return changed
    except Exception:
        logger.exception("[Text] Could not update a phone number")
        return False


# ---------------------------------------------------------------------------
# Small shared state (Redis): handling each inbound text once, counting wrong
# codes, remembering which conversation a follow-up belongs to.
# ---------------------------------------------------------------------------


def _redis():
    try:
        from utils.cache.redis_client import get_redis_client
        return get_redis_client()
    except Exception:
        return None


def count_within(key: str, seconds: int = 3600) -> Optional[int]:
    """Count one more use of *key* in its window. Returns the count, or None without Redis."""
    client = _redis()
    if client is None:
        return None
    try:
        count = client.incr(key)
        if count == 1:
            client.expire(key, seconds)
        return int(count)
    except Exception:
        logger.warning("[Text] Rate limit check failed", exc_info=True)
        return None


def claim_once(key: str, seconds: int) -> bool:
    """True the first time *key* is seen in *seconds*.

    False without Redis: what cannot be counted is not done, so an outage
    cannot turn "one reply a day" into a reply to every text.
    """
    client = _redis()
    if client is None:
        return False
    try:
        return bool(client.set(key, "1", nx=True, ex=seconds))
    except Exception:
        logger.warning("[Text] Could not claim %s", key.split(":")[0], exc_info=True)
        return False


def remember(key: str, value: str, seconds: int) -> None:
    client = _redis()
    if client is None:
        return
    try:
        client.set(key, value, ex=seconds)
    except Exception:
        logger.warning("[Text] Could not remember %s", key.split(":")[0], exc_info=True)


def recall(key: str) -> Optional[str]:
    client = _redis()
    if client is None:
        return None
    try:
        value = client.get(key)
    except Exception:
        return None
    if value is None:
        return None
    return value.decode() if isinstance(value, bytes) else str(value)
