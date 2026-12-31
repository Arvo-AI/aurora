"""Phone numbers: who owns one, who may be texted, and who a text came from.

rca_notification_phones is not row-level-security protected (an inbound text
carries only a phone number), so every query here states its own scope.

A number belongs to one Aurora user, the way a Slack identity does: a question
texted from it runs as that person, with their role. It counts only while that
person is still a member of the organization: removing someone from Aurora also
ends their texts and their ability to ask Aurora questions by text.

Across the install a phone number is confirmed for one person at a time: the
last one who texted a code from that phone. Rows that are still waiting for a
code claim nothing, so adding a number can never keep it from its real owner.
"""

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)

_MEMBER_JOIN = "JOIN users u ON u.id = p.user_id AND u.org_id = p.org_id"

# What add_number answers.
ADDED, ALREADY_CONFIRMED, USER_LIMIT, ORG_LIMIT = "added", "already_confirmed", "user_limit", "org_limit"


# ---------------------------------------------------------------------------
# Inbound texts and outbound notices
# ---------------------------------------------------------------------------


def find_sender(phone: str, strict: bool = False) -> Optional[Dict]:
    """The confirmed owner of *phone*, still a member of their organization, or None.

    *strict*: a lookup that fails is raised, and not answered with "nobody".
    """
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT p.id, p.org_id, p.user_id, p.is_enabled "
                "FROM rca_notification_phones p " + _MEMBER_JOIN + " "
                "WHERE p.phone = %s AND p.is_verified = TRUE",
                (phone,),
            )
            row = cursor.fetchone()
    except Exception:
        logger.exception("[Text] Could not look up a sender")
        if strict:
            raise
        return None
    if not row:
        return None
    return {"id": row[0], "org_id": row[1], "user_id": row[2], "is_enabled": row[3] is not False}


def pending_for(phone: str) -> List[Dict]:
    """Every row of *phone* that still waits for its code, whoever added it."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT p.id, p.verification_code, p.verification_code_expires_at "
                "FROM rca_notification_phones p " + _MEMBER_JOIN + " "
                "WHERE p.phone = %s AND p.is_verified = FALSE",
                (phone,),
            )
            return [{"id": r[0], "code": r[1], "code_expires_at": r[2]} for r in cursor.fetchall()]
    except Exception:
        logger.exception("[Text] Could not look up pending numbers")
        return []


def confirm(phone_id: int, phone: str) -> bool:
    """Mark a waiting row confirmed. True when it was waiting.

    Texting the code proves who holds the phone now, so any earlier
    confirmation of the same number (another person, another organization,
    someone who has since left) ends in the same transaction.
    """
    now = datetime.now()
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM rca_notification_phones WHERE phone = %s AND is_verified = TRUE AND id <> %s",
                (phone, phone_id),
            )
            cursor.execute(
                "UPDATE rca_notification_phones SET is_verified = TRUE, is_enabled = TRUE, verified_at = %s, "
                "consented_at = COALESCE(consented_at, %s), "
                "verification_code = NULL, verification_code_expires_at = NULL "
                "WHERE id = %s AND is_verified = FALSE",
                (now, now, phone_id),
            )
            changed = cursor.rowcount > 0
            if changed:
                conn.commit()
            else:
                conn.rollback()
            return changed
    except Exception:
        logger.exception("[Text] Could not confirm a phone number")
        return False


def org_recipients(org_id: str) -> List[str]:
    """Confirmed, switched-on numbers of current members of *org_id*."""
    return [phone for phone, _timezone in org_recipients_with_timezone(org_id)]


def org_recipients_with_timezone(org_id: str) -> List[Tuple[str, Optional[str]]]:
    """The same numbers, each with its owner's timezone (None when they saved none)."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT p.phone, u.timezone FROM rca_notification_phones p " + _MEMBER_JOIN + " "
                "WHERE p.org_id = %s AND p.is_verified = TRUE AND p.is_enabled = TRUE "
                "ORDER BY p.verified_at ASC",
                (org_id,),
            )
            return [(row[0], row[1] or None) for row in cursor.fetchall()]
    except Exception:
        logger.exception("[Text] Could not fetch text recipients")
        return []


def org_people(org_id: str, everyone: bool = False) -> List[Dict[str, Any]]:
    """The people of *org_id* who can be texted, each with their numbers; with *everyone*, the others too.

    One entry per person, in the order their first number was confirmed. What
    is known of them elsewhere (GitHub login, Slack identity) comes along: it is
    how an incident is matched to the people it concerns.
    """
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT u.id, u.name, u.email, u.role, u.github_login, u.slack_team_id, u.slack_user_id, "
                "u.timezone, p.phone FROM users u LEFT JOIN rca_notification_phones p ON p.user_id = u.id "
                "AND p.org_id = u.org_id AND p.is_verified = TRUE AND p.is_enabled = TRUE "
                "WHERE u.org_id = %s AND (%s OR p.id IS NOT NULL) ORDER BY p.verified_at ASC",
                (org_id, everyone),
            )
            rows = cursor.fetchall()
    except Exception:
        logger.exception("[Text] Could not fetch the people who can be texted")
        return []
    people: Dict[str, Dict[str, Any]] = {}
    for user_id, name, email, role, github_login, slack_team_id, slack_user_id, timezone, phone in rows:
        person = people.setdefault(str(user_id), {
            "user_id": str(user_id), "name": name or "", "email": email or "", "role": role or "",
            "github_login": github_login or "", "slack_team_id": slack_team_id or "",
            "slack_user_id": slack_user_id or "", "timezone": timezone, "phones": [],
        })
        if phone:
            person["phones"].append(phone)
    return list(people.values())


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
    return bool(sender and sender["is_enabled"])


# ---------------------------------------------------------------------------
# Settings: a person's own numbers, and the organization's for its admins
# ---------------------------------------------------------------------------


def list_numbers(org_id: str, user_id: str, everyone: bool) -> List[Dict[str, Any]]:
    """*user_id*'s numbers in *org_id*, or with *everyone* all of the organization's.

    Only numbers whose owner is still a member: what is listed is what the
    send paths use.
    """
    sql = (
        "SELECT p.id, p.phone, p.is_verified, p.is_enabled, p.created_at, p.verified_at, "
        "       p.verification_code, p.verification_code_expires_at, "
        "       p.user_id, u.name, u.email, p.added_by, a.name, a.email "
        "FROM rca_notification_phones p " + _MEMBER_JOIN + " "
        "LEFT JOIN users a ON a.id = p.added_by "
        "WHERE p.org_id = %s"
    )
    params: tuple = (org_id,)
    if not everyone:
        sql += " AND p.user_id = %s"
        params += (user_id,)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        cursor.execute(sql + " ORDER BY p.created_at DESC, p.id DESC", params)
        rows = cursor.fetchall()
    return [
        {
            "id": r[0], "phone": r[1], "is_verified": bool(r[2]), "is_enabled": r[3] is not False,
            "created_at": r[4], "verified_at": r[5], "code": r[6], "code_expires_at": r[7],
            "owner_id": r[8], "owner_name": r[9], "owner_email": r[10],
            "added_by": r[11], "added_by_name": r[12] or r[13],
        }
        for r in rows
    ]


def org_members(org_id: str) -> List[Dict[str, Any]]:
    """The people a number can belong to: [{'id', 'name', 'email'}]."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT id, name, email FROM users WHERE org_id = %s ORDER BY name, email", (org_id,))
        return [{"id": r[0], "name": r[1], "email": r[2]} for r in cursor.fetchall()]


def add_number(org_id: str, owner_id: str, added_by: str, phone: str, code: str,
               expires_at: datetime, consented: bool, user_limit: int, org_limit: int) -> str:
    """Put *phone* on *owner_id*'s account, waiting for *code*.

    Looks only at the owner's own rows: whether anyone else has the number is
    neither checked nor revealed. Adding a number that is already waiting
    gives it a fresh code and leaves its owner as it was.
    """
    now = datetime.now()
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            "SELECT id, is_verified FROM rca_notification_phones WHERE user_id = %s AND org_id = %s AND phone = %s",
            (owner_id, org_id, phone),
        )
        existing = cursor.fetchone()
        if existing and existing[1]:
            return ALREADY_CONFIRMED
        if existing:
            cursor.execute(
                "UPDATE rca_notification_phones SET verification_code = %s, verification_code_expires_at = %s, "
                "consented_at = COALESCE(%s, consented_at) WHERE id = %s",
                (code, expires_at, now if consented else None, existing[0]),
            )
        else:
            cursor.execute(
                "SELECT COUNT(*) FILTER (WHERE user_id = %s), COUNT(*) FROM rca_notification_phones WHERE org_id = %s",
                (owner_id, org_id),
            )
            own, total = cursor.fetchone()
            if own >= user_limit:
                return USER_LIMIT
            if total >= org_limit:
                return ORG_LIMIT
            cursor.execute(
                "INSERT INTO rca_notification_phones "
                "(user_id, org_id, phone, verification_code, verification_code_expires_at, consented_at, added_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (owner_id, org_id, phone, code, expires_at, now if consented else None, added_by),
            )
        conn.commit()
    return ADDED


def new_code(phone_id: int, org_id: str, owner_id: str, code: str, expires_at: datetime) -> Optional[str]:
    """A fresh code for one of *owner_id*'s waiting numbers. Returns the number, or None."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            "UPDATE rca_notification_phones SET verification_code = %s, verification_code_expires_at = %s "
            "WHERE id = %s AND org_id = %s AND user_id = %s AND is_verified = FALSE RETURNING phone",
            (code, expires_at, phone_id, org_id, owner_id),
        )
        row = cursor.fetchone()
        conn.commit()
    return row[0] if row else None


def switch(phone_id: int, org_id: str, is_enabled: bool, owner_id: Optional[str] = None) -> bool:
    """Turn texts to a confirmed number on or off. *owner_id* limits it to that person's numbers."""
    return _change(
        "UPDATE rca_notification_phones SET is_enabled = %s WHERE id = %s AND org_id = %s AND is_verified = TRUE",
        (is_enabled, phone_id, org_id), owner_id,
    )


def remove(phone_id: int, org_id: str, owner_id: Optional[str] = None) -> bool:
    """Remove a number. *owner_id* limits it to that person's numbers."""
    return _change("DELETE FROM rca_notification_phones WHERE id = %s AND org_id = %s", (phone_id, org_id), owner_id)


# ---------------------------------------------------------------------------
# A person's timezone
# ---------------------------------------------------------------------------

_TIMEZONE_NAME = re.compile(r"^[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+)*$")
_TIMEZONE_MAX_LENGTH = 64


def valid_timezone(name: Any) -> Optional[str]:
    """*name* when it is a timezone this server knows, like America/Los_Angeles; else None."""
    if not isinstance(name, str) or not name or len(name) > _TIMEZONE_MAX_LENGTH:
        return None
    if not _TIMEZONE_NAME.match(name):
        return None
    try:
        ZoneInfo(name)
    except Exception:
        return None
    return name


def timezone_of(user_id: str, org_id: str) -> Optional[str]:
    """The timezone *user_id* saved, or None."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT timezone FROM users WHERE id = %s AND org_id = %s", (user_id, org_id))
        row = cursor.fetchone()
    return (row[0] or None) if row else None


def set_timezone(user_id: str, org_id: str, name: str, only_if_unset: bool = False) -> bool:
    """Save *name* as *user_id*'s timezone. With *only_if_unset* a saved one is left alone."""
    sql = "UPDATE users SET timezone = %s WHERE id = %s AND org_id = %s"
    if only_if_unset:
        sql += " AND timezone IS NULL"
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        cursor.execute(sql, (name, user_id, org_id))
        changed = cursor.rowcount > 0
        conn.commit()
        return changed


def _change(sql: str, params: tuple, owner_id: Optional[str]) -> bool:
    if owner_id is not None:
        sql += " AND user_id = %s"
        params += (owner_id,)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        cursor.execute(sql, params)
        changed = cursor.rowcount > 0
        conn.commit()
        return changed


def set_enabled(phone_id: int, is_enabled: bool) -> bool:
    """STOP or START by text, from the phone itself. True when the number is there and confirmed."""
    try:
        return _change(
            "UPDATE rca_notification_phones SET is_enabled = %s WHERE id = %s AND is_verified = TRUE",
            (is_enabled, phone_id), None,
        )
    except Exception:
        logger.exception("[Text] Could not switch a phone number")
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
        # Created with its expiry in one command, then counted: an increment
        # that succeeded while a separate EXPIRE failed would leave a counter
        # that never resets, and a number locked out for good.
        client.set(key, 0, nx=True, ex=seconds)
        count = int(client.incr(key))
        if client.ttl(key) == -1:
            # It expired between the two commands and the increment made it anew.
            client.expire(key, seconds)
        return count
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


def notice_key(owner: Dict, phone: str) -> str:
    """Where the notice *phone* last got is kept: under its owner, so a number that changes hands takes none along."""
    return "text_notice:%s:%s:%s" % (owner["org_id"], owner["user_id"], phone)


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
