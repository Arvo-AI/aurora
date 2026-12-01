"""Orgs the CLI creates with no sign-up, and how a person takes one over.

`aurora setup` on a laptop with no account gets an org of its own straight
away: a placeholder owner, the usual seeding, and one install. It works for a
limited time. The claim link moves it into a real account:

- Someone who has just signed up, with an org that holds nothing yet, joins the
  unclaimed org and keeps what Aurora has already learned there. Their own
  empty org is removed and its name carried over.
- Someone whose org is already in use keeps their org. The laptop moves into
  it and the unclaimed org is removed. Aurora maps the laptop again from there.
"""

import hashlib
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import bcrypt

from services.laptop import store, unclaimed_ttl_hours
from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)

PLACEHOLDER_EMAIL_DOMAIN = "unclaimed.aurora.invalid"
PLACEHOLDER_NAME = "Aurora CLI"
_STATE_TTL_SECONDS = 30
_state_cache: Dict[str, Tuple[float, "ClaimState"]] = {}


@dataclass(frozen=True)
class ClaimState:
    unclaimed: bool = False
    expired: bool = False
    expires_at: Any = None


class ClaimError(Exception):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def frontend_url() -> str:
    return (os.getenv("FRONTEND_URL") or "http://localhost:3000").rstrip("/")


def claim_url(code: str) -> str:
    return "%s/laptop/claim?code=%s" % (frontend_url(), code)


def _set_org(cursor, org_id: str) -> None:
    """Scope the rest of this transaction to *org_id* without committing it."""
    cursor.execute("SELECT set_config('myapp.current_org_id', %s, false)", (org_id,))


def _seed(org_id: str, user_id: str) -> None:
    """What sign-up does after its commit. Each step is best-effort, as there."""
    try:
        from utils.auth.enforcer import assign_role_to_user
        assign_role_to_user(user_id, "admin", org_id)
    except Exception:
        logger.warning("[Laptop] could not assign the placeholder's role in org %s", org_id, exc_info=True)
    try:
        from utils.auth.command_policy import seed_default_command_policy
        seed_default_command_policy(org_id, user_id)
    except Exception:
        logger.warning("[Laptop] could not seed the command policy for org %s", org_id, exc_info=True)
    try:
        from utils.auth.tool_registry import seed_org_tool_permissions
        seed_org_tool_permissions(org_id, user_id)
    except Exception:
        logger.warning("[Laptop] could not seed tool permissions for org %s", org_id, exc_info=True)


def create_unclaimed(*, name: str = "", platform: str = "", cli_version: str = "",
                     agent: str = "") -> Dict[str, Any]:
    """Create an org nobody signed up for, with its first laptop. Returns what the CLI keeps."""
    short = uuid.uuid4().hex[:10]
    email = "laptop-%s@%s" % (short, PLACEHOLDER_EMAIL_DOMAIN)
    # Nobody can sign in as the placeholder: its password is random bytes, never returned.
    password_hash = bcrypt.hashpw(os.urandom(32), bcrypt.gensalt()).decode("utf-8")
    code = secrets.token_urlsafe(24)
    hours = unclaimed_ttl_hours()

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO users (email, password_hash, name, role, email_verified, created_at)
               VALUES (%s, %s, %s, 'admin', TRUE, NOW()) RETURNING id""",
            (email, password_hash, PLACEHOLDER_NAME),
        )
        user_id = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO organizations (id, name, slug, created_by)
               VALUES (gen_random_uuid()::TEXT, %s, %s, %s) RETURNING id""",
            ("Unclaimed laptop %s" % short, "unclaimed-%s" % short, user_id),
        )
        org_id = cur.fetchone()[0]
        cur.execute("UPDATE users SET org_id = %s WHERE id = %s", (org_id, user_id))
        cur.execute(
            """INSERT INTO laptop_claims (org_id, placeholder_user_id, code_hash, expires_at)
               VALUES (%s, %s, %s, NOW() + %s * INTERVAL '1 hour') RETURNING expires_at""",
            (org_id, user_id, hash_code(code), hours),
        )
        expires_at = cur.fetchone()[0]
        _set_org(cur, org_id)
        install_id, token = store.create_install(
            cur, org_id, user_id, name=name, platform=platform, cli_version=cli_version, agent=agent,
        )
        conn.commit()

    _seed(org_id, user_id)
    logger.info("[Laptop] created an unclaimed org %s with its first laptop", org_id)
    return {
        "token": token,
        "install_id": install_id,
        "org_id": org_id,
        "claim_url": claim_url(code),
        "claim_expires_at": expires_at.isoformat(),
    }


def claim_state(org_id: str) -> ClaimState:
    """Whether *org_id* is still unclaimed, and whether its time has run out."""
    cached = _state_cache.get(org_id)
    now = time.monotonic()
    if cached and now - cached[0] < _STATE_TTL_SECONDS:
        return cached[1]
    state = ClaimState()
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT claimed_at IS NULL, expires_at < NOW(), expires_at "
            "FROM laptop_claims WHERE org_id = %s",
            (org_id,),
        )
        row = cur.fetchone()
        conn.commit()
    if row and row[0]:
        state = ClaimState(unclaimed=True, expired=bool(row[1]), expires_at=row[2])
    if len(_state_cache) > 5000:
        _state_cache.clear()
    _state_cache[org_id] = (now, state)
    return state


def _holds_nothing(cursor, org_id: str, user_id: str) -> bool:
    """Whether *org_id* is an org one person just made and has not used."""
    cursor.execute("SELECT COUNT(*) FROM users WHERE org_id = %s", (org_id,))
    if cursor.fetchone()[0] != 1:
        return False
    _set_org(cursor, org_id)
    for table in ("incidents", "user_tokens", "user_connections", "laptop_installs",
                  "detection_checks"):
        cursor.execute('SELECT EXISTS (SELECT 1 FROM "%s" WHERE org_id = %%s)' % table, (org_id,))
        if cursor.fetchone()[0]:
            return False
    return True


def _take_claim(cursor, code: str, user_id: str) -> Tuple[Optional[str], str, Optional[ClaimError]]:
    """Mark the claim as this person's: (unclaimed_org_id, placeholder_user_id, refusal).

    A refusal is returned, not raised: an exception leaving a pooled
    connection's block is logged as a connection error, and a wrong link is not one.
    """
    cursor.execute(
        "SELECT org_id, placeholder_user_id, claimed_at, claimed_by FROM laptop_claims "
        "WHERE code_hash = %s FOR UPDATE",
        (hash_code(code),),
    )
    row = cursor.fetchone()
    if not row:
        return None, "", ClaimError("This claim link is not valid.", 404)
    org_id, placeholder, claimed_at, claimed_by = row
    if claimed_at is not None and claimed_by != user_id:
        return None, "", ClaimError("This laptop has already been claimed.", 409)
    cursor.execute(
        "UPDATE laptop_claims SET claimed_at = COALESCE(claimed_at, NOW()), claimed_by = %s "
        "WHERE org_id = %s",
        (user_id, org_id),
    )
    return org_id, placeholder, None


def _release_claim(org_id: str) -> None:
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE laptop_claims SET claimed_at = NULL, claimed_by = NULL WHERE org_id = %s",
            (org_id,),
        )
        conn.commit()


def _join_unclaimed(cursor, user_id: str, own_org: Optional[str], unclaimed_org: str) -> str:
    """The person joins the unclaimed org as its admin and their empty org goes away."""
    from routes.org_routes import _transfer_user_to_org

    carried = None
    if own_org:
        cursor.execute("SELECT name, slug FROM organizations WHERE id = %s", (own_org,))
        carried = cursor.fetchone()
        _set_org(cursor, own_org)
    _transfer_user_to_org(cursor, user_id, own_org, unclaimed_org, "admin")
    if carried:
        cursor.execute(
            "UPDATE organizations SET name = %s, slug = %s, updated_at = NOW() WHERE id = %s",
            (carried[0], carried[1], unclaimed_org),
        )
    # The laptop now belongs to a person, so what runs next runs as them.
    cursor.execute("SET LOCAL myapp.laptop_token_resolve = 'true'")
    cursor.execute("UPDATE laptop_installs SET user_id = %s WHERE org_id = %s", (user_id, unclaimed_org))
    return "joined"


def _move_laptops(cursor, user_id: str, own_org: str, unclaimed_org: str, placeholder: str) -> str:
    """The laptops move into the person's own org and the unclaimed org is removed."""
    from routes.org_routes import _cleanup_empty_org

    cursor.execute("SET LOCAL myapp.laptop_token_resolve = 'true'")
    cursor.execute(
        "UPDATE laptop_installs SET org_id = %s, user_id = %s WHERE org_id = %s",
        (own_org, user_id, unclaimed_org),
    )
    cursor.execute("UPDATE users SET org_id = NULL WHERE id = %s", (placeholder,))
    _set_org(cursor, unclaimed_org)
    cursor.execute("SAVEPOINT laptop_cleanup")
    try:
        _cleanup_empty_org(cursor, unclaimed_org)
        cursor.execute("DELETE FROM users WHERE id = %s", (placeholder,))
        cursor.execute("RELEASE SAVEPOINT laptop_cleanup")
    except Exception:
        # Left behind as an org with no members and a user with no org: nothing
        # can sign in to either. The laptops have already moved.
        cursor.execute("ROLLBACK TO SAVEPOINT laptop_cleanup")
        logger.warning("[Laptop] could not remove unclaimed org %s after a claim", unclaimed_org,
                       exc_info=True)
    return "moved"


def claim(user_id: str, code: str) -> Dict[str, Any]:
    """Give the unclaimed org behind *code* to *user_id*. Raises ClaimError."""
    code = (code or "").strip()
    if not code or len(code) > 128:
        raise ClaimError("This claim link is not valid.", 404)

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        unclaimed_org, placeholder, refusal = _take_claim(cur, code, user_id)
        conn.commit()
    if refusal:
        raise refusal

    old_org = None
    outcome = ""
    new_org = unclaimed_org
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT org_id FROM users WHERE id = %s FOR UPDATE", (user_id,))
            row = cur.fetchone()
            if not row:
                outcome = "no_user"
            elif row[0] == unclaimed_org:
                outcome = "already"
            else:
                old_org = row[0]
                if old_org is None or _holds_nothing(cur, old_org, user_id):
                    outcome = _join_unclaimed(cur, user_id, old_org, unclaimed_org)
                else:
                    outcome = _move_laptops(cur, user_id, old_org, unclaimed_org, placeholder)
                    new_org = old_org
            conn.commit()
    except Exception:
        _release_claim(unclaimed_org)
        logger.exception("[Laptop] claim failed for org %s", unclaimed_org)
        raise ClaimError("The claim could not be completed. Nothing was changed.", 500)
    if outcome == "no_user":
        _release_claim(unclaimed_org)
        raise ClaimError("User not found.", 404)

    _state_cache.pop(unclaimed_org, None)
    store._resolve_cache.clear()
    if outcome == "moved":
        # The laptops reach the same things from a new org, which has no map of them yet.
        from services.laptop import onboarding
        onboarding.start_mapping(user_id, new_org)
    if outcome == "joined":
        try:
            from utils.auth.enforcer import (
                assign_role_to_user, get_user_roles_in_org, remove_role_from_user,
            )
            if old_org:
                for role in get_user_roles_in_org(user_id, old_org):
                    remove_role_from_user(user_id, role, old_org)
            assign_role_to_user(user_id, "admin", unclaimed_org)
        except Exception:
            logger.error("[Laptop] could not move roles for a claim into org %s", unclaimed_org,
                         exc_info=True)
    return {"outcome": outcome, "org_id": new_org}
