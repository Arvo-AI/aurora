"""Laptop installs in the database: who they belong to and what they say they have.

A token identifies one install. Only its SHA-256 is stored, so a copy of the
table cannot be replayed against the API.
"""

import hashlib
import json
import logging
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "aurora_cli_"
_MAX_INVENTORY_BYTES = 256 * 1024
_MAX_INSTALLS_PER_ORG = 50

# A resolved token is trusted for this long before the row is read again, so a
# laptop polling every few seconds costs one query per window. A revoked token
# keeps working for at most this long.
_RESOLVE_TTL_SECONDS = 15
_resolve_cache: Dict[str, Tuple[float, Optional["Install"]]] = {}


@dataclass(frozen=True)
class Install:
    id: str
    org_id: str
    user_id: str
    name: str = ""
    inventory: Dict[str, Any] = field(default_factory=dict)
    created_at: Any = None
    last_seen_at: Any = None
    cli_version: str = ""
    platform: str = ""
    # Whether the owner lets the rest of the org run commands through it.
    shared: bool = False


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(40)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _install(row) -> Install:
    inventory = row[4] if isinstance(row[4], dict) else {}
    return Install(
        id=str(row[0]), org_id=row[1], user_id=row[2], name=row[3] or "",
        inventory=inventory, created_at=row[5], last_seen_at=row[6],
        cli_version=row[7] or "", platform=row[8] or "", shared=bool(row[9]),
    )


_COLUMNS = ("id, org_id, user_id, name, inventory, created_at, last_seen_at, "
            "cli_version, platform, shared")


@contextmanager
def org_cursor(user_id: str, org_id: str):
    """A cursor scoped to *org_id*. Commits when the block ends without raising."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        if not set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix="[Laptop]"):
            raise RuntimeError("no org context for laptop store")
        yield cur
        conn.commit()


def resolve_token(token: str) -> Optional[Install]:
    """The active install *token* belongs to, or None.

    Runs before any org context exists, so it opts in to the token-resolve
    policy on laptop_installs (same pattern as mcp_tokens).
    """
    if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 128:
        return None
    digest = hash_token(token)
    cached = _resolve_cache.get(digest)
    now = time.monotonic()
    if cached and now - cached[0] < _RESOLVE_TTL_SECONDS:
        return cached[1]
    install = None
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL myapp.laptop_token_resolve = 'true'")
        cur.execute(
            "SELECT " + _COLUMNS + " FROM laptop_installs "
            "WHERE token_hash = %s AND status = 'active'",
            (digest,),
        )
        row = cur.fetchone()
        conn.commit()
    if row:
        install = _install(row)
    if len(_resolve_cache) > 5000:
        _resolve_cache.clear()
    _resolve_cache[digest] = (now, install)
    return install


def forget_token(token_hash: str) -> None:
    _resolve_cache.pop(token_hash, None)


def create_install(cursor, org_id: str, user_id: str, *, name: str = "", platform: str = "",
                   cli_version: str = "", agent: str = "") -> Tuple[Optional[str], str]:
    """Insert an install and return (install_id, token). (None, reason) when refused.

    The token is returned once and never stored.
    """
    cursor.execute(
        "SELECT COUNT(*) FROM laptop_installs WHERE org_id = %s AND status = 'active'",
        (org_id,),
    )
    if cursor.fetchone()[0] >= _MAX_INSTALLS_PER_ORG:
        return None, "this organization already has %d laptops connected" % _MAX_INSTALLS_PER_ORG
    token = new_token()
    cursor.execute(
        """INSERT INTO laptop_installs (org_id, user_id, token_hash, name, platform, cli_version, agent)
           VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (org_id, user_id, hash_token(token), (name or "")[:255], (platform or "")[:64],
         (cli_version or "")[:32], (agent or "")[:64]),
    )
    return str(cursor.fetchone()[0]), token


def save_inventory(cursor, install_id: str, inventory: Dict[str, Any]) -> bool:
    """Store what the laptop says it has. False when it is too large to keep."""
    body = json.dumps(inventory, separators=(",", ":"))
    if len(body.encode("utf-8")) > _MAX_INVENTORY_BYTES:
        return False
    cursor.execute(
        "UPDATE laptop_installs SET inventory = %s::jsonb, inventory_at = NOW() WHERE id = %s",
        (body, install_id),
    )
    return cursor.rowcount == 1


def touch(install_id: str) -> None:
    """Record that the laptop was just heard from. Never raises."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL myapp.laptop_token_resolve = 'true'")
            cur.execute("UPDATE laptop_installs SET last_seen_at = NOW() WHERE id = %s", (install_id,))
            conn.commit()
    except Exception:
        logger.debug("[Laptop] could not record last_seen for an install", exc_info=True)


def list_installs(cursor, org_id: str) -> List[Install]:
    cursor.execute(
        "SELECT " + _COLUMNS + " FROM laptop_installs "
        "WHERE org_id = %s AND status = 'active' ORDER BY created_at",
        (org_id,),
    )
    return [_install(row) for row in cursor.fetchall()]


def org_installs(user_id: str, org_id: str) -> List[Install]:
    """Active installs of *org_id*, read with that org's context. [] on any failure."""
    try:
        with org_cursor(user_id, org_id) as cur:
            return list_installs(cur, org_id)
    except Exception:
        logger.exception("[Laptop] could not list installs for an org")
        return []


def owner_names(user_ids) -> Dict[str, str]:
    """What to call each of these people: their name, else their email. {} on any failure."""
    ids = sorted({user_id for user_id in user_ids if user_id})
    if not ids:
        return {}
    try:
        # `users` is not RLS-protected.
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, name, email FROM users WHERE id = ANY(%s)", (ids,))
            return {row[0]: (row[1] or row[2] or "") for row in cur.fetchall()}
    except Exception:
        logger.warning("[Laptop] could not read who owns the laptops", exc_info=True)
        return {}


def owner_of(cursor, org_id: str, install_id: str) -> Optional[str]:
    """The user an active laptop of *org_id* belongs to, or None when there is no such laptop."""
    cursor.execute(
        "SELECT user_id FROM laptop_installs WHERE id::text = %s AND org_id = %s AND status = 'active'",
        (install_id, org_id),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def set_shared(cursor, org_id: str, install_id: str, owner_id: str, shared: bool) -> bool:
    """Share a laptop with its org, or stop. Only its owner can: it is their logins.

    False when there is no such active laptop of *owner_id* in *org_id*.
    """
    cursor.execute(
        "UPDATE laptop_installs SET shared = %s "
        "WHERE id::text = %s AND org_id = %s AND user_id = %s AND status = 'active' RETURNING token_hash",
        (bool(shared), install_id, org_id, owner_id),
    )
    row = cursor.fetchone()
    if row:
        forget_token(row[0])
    return bool(row)


def revoke_install(cursor, org_id: str, install_id: str) -> bool:
    cursor.execute(
        "UPDATE laptop_installs SET status = 'revoked' "
        "WHERE id = %s AND org_id = %s AND status = 'active' RETURNING token_hash",
        (install_id, org_id),
    )
    row = cursor.fetchone()
    if row:
        forget_token(row[0])
    return bool(row)


def revoke_user_installs(cursor, org_id: str, user_id: str) -> int:
    """Revoke every laptop *user_id* connected to *org_id*. Returns how many.

    For when a person stops being a member. A laptop is that person's own
    logins: once they have left, the org's commands must not be sent to it and
    its findings must not reach it. *cursor* is already scoped to the org, and
    the caller commits.
    """
    cursor.execute(
        "UPDATE laptop_installs SET status = 'revoked' "
        "WHERE org_id = %s AND user_id = %s AND status = 'active' RETURNING token_hash",
        (org_id, user_id),
    )
    rows = cursor.fetchall()
    for (token_hash,) in rows:
        forget_token(token_hash)
    return len(rows)


def revoke_if_demoted(user_id: str, org_id: str) -> int:
    """Disconnect *user_id*'s laptops in *org_id* if their role can no longer connect one.

    Connecting a laptop takes connectors:write. Someone whose role was lowered
    below that keeps no laptop they could not connect today. Call it once the
    new role is in force. Never raises: a role change must not fail over this,
    and when the permission cannot be read, nothing is revoked.
    """
    if not user_id or not org_id:
        return 0
    try:
        from utils.auth.enforcer import enforce_with_reload
        if enforce_with_reload(user_id, org_id, "connectors", "write"):
            return 0
        with org_cursor(user_id, org_id) as cur:
            count = revoke_user_installs(cur, org_id, user_id)
    except Exception:
        logger.exception("[Laptop] could not check a role change against the laptops of org %s", sanitize(org_id))
        return 0
    if count:
        logger.info("[Laptop] revoked %d laptop(s) in org %s: the owner's role can no longer connect one",
                    count, sanitize(org_id))
    return count


def revoke_self(install: Install) -> None:
    """The laptop asked to be disconnected (aurora uninstall)."""
    with org_cursor(install.user_id, install.org_id) as cur:
        revoke_install(cur, install.org_id, install.id)
