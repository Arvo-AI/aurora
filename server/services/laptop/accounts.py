"""Orgs the CLI creates with no sign-up, and how a person takes one over.

`aurora setup` on a laptop with no account gets an org of its own straight
away: a placeholder owner, the usual seeding, and one install. It works for a
limited time. The claim link moves it into a real account:

- Someone who has just signed up, with an org that holds nothing yet, joins the
  unclaimed org and keeps what Aurora has already learned there. Their own
  empty org is removed and its name carried over.
- Someone whose org is already in use keeps their org. The laptop moves into
  it and the unclaimed org is removed. Aurora maps the laptop again from there.

Someone with no Aurora account does not fill in a form first. The link signs
them in as the workspace's own first user (`enter`), and the workspace becomes
theirs to keep when they give that user an email and a password (`keep`).
"""

import hashlib
import logging
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import bcrypt

from services.laptop import store, unclaimed_ttl_hours
from utils.auth import normalize_email
from utils.auth.handoff import mint_handoff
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
    """A refusal the person is shown. *message* is always a sentence written in this module."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.message = message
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
    from services.actions.system_actions import seed_system_actions
    seed_system_actions(org_id, user_id)  # logs its own failure


# How long a claim link works. It is the only proof that the person opening it
# is the laptop's, and it is shown inside a coding agent's transcript: it has
# to be dead long before anyone else reads that transcript. The laptop gets a
# new one whenever it asks (`aurora claim`).
CLAIM_LINK_MINUTES = 60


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
            """INSERT INTO laptop_claims (org_id, placeholder_user_id, code_hash, expires_at, code_expires_at)
               VALUES (%s, %s, %s, NOW() + %s * INTERVAL '1 hour', NOW() + %s * INTERVAL '1 minute')
               RETURNING expires_at, code_expires_at""",
            (org_id, user_id, hash_code(code), hours, CLAIM_LINK_MINUTES),
        )
        expires_at, link_expires_at = cur.fetchone()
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
        "claim_link_expires_at": link_expires_at.isoformat(),
        "claim_expires_at": expires_at.isoformat(),
    }


def created_last_hour() -> int:
    """How many workspaces were created with no sign-up in the last hour, across the install."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM laptop_claims WHERE created_at > NOW() - INTERVAL '1 hour'")
        row = cur.fetchone()
        conn.commit()
    return int(row[0]) if row else 0


def new_claim_link(org_id: str) -> Optional[Dict[str, Any]]:
    """A fresh claim link for an org nobody has claimed yet. The link before it stops working.

    None when the org is not unclaimed: it was claimed, or a person made it.
    An org past its time can still be claimed, so it still gets a link.
    """
    code = secrets.token_urlsafe(24)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE laptop_claims SET code_hash = %s, code_expires_at = NOW() + %s * INTERVAL '1 minute' "
            "WHERE org_id = %s AND claimed_at IS NULL RETURNING code_expires_at",
            (hash_code(code), CLAIM_LINK_MINUTES, org_id),
        )
        row = cur.fetchone()
        conn.commit()
    if not row:
        return None
    return {"claim_url": claim_url(code), "claim_link_expires_at": row[0].isoformat()}


def belongs_to(install: "store.Install") -> Dict[str, str]:
    """Where a laptop is, for its owner to see: the org's name and who the laptop belongs to."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        # Neither table is row-level secured.
        cur.execute(
            "SELECT o.name, u.name, u.email FROM organizations o "
            "LEFT JOIN users u ON u.id = %s WHERE o.id = %s",
            (install.user_id, install.org_id),
        )
        row = cur.fetchone()
        conn.commit()
    if not row:
        return {"org": "", "owner": ""}
    return {"org": row[0] or "", "owner": row[2] or row[1] or ""}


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


# Every table that carries an org, read from the schema so a table added later
# is looked at without being listed here.
_ORG_TABLES_SQL = """
    SELECT c.table_name
    FROM information_schema.columns c
    JOIN information_schema.tables t
      ON t.table_name = c.table_name
     AND t.table_schema = c.table_schema
     AND t.table_type = 'BASE TABLE'
    WHERE c.table_schema = 'public'
      AND c.column_name = 'org_id'
    ORDER BY c.table_name
"""
# What sign-up itself writes for every org (routes/auth_routes.py: the
# `register` audit event and the two seeds), and the two tables a move between
# orgs never touches. Rows here do not make an org one that is in use.
_NOT_USE = frozenset({
    "users", "user_preferences", "audit_log", "org_command_policies", "org_tool_permissions",
})
_TABLE_NAME = re.compile(r"[a-z_][a-z0-9_]*\Z")


def _holds_nothing(cursor, org_id: str, user_id: str) -> bool:
    """Whether *org_id* is an org one person just made and has not used.

    A yes lets the claim remove that org with everything in it, so the answer
    is yes only when no table that carries an org has a row for this one. A
    table that cannot be looked at counts as holding something: the laptops
    then move into the person's org and nothing of theirs is removed.
    """
    cursor.execute("SELECT COUNT(*) FROM users WHERE org_id = %s", (org_id,))
    if cursor.fetchone()[0] != 1:
        return False
    _set_org(cursor, org_id)
    cursor.execute(_ORG_TABLES_SQL)
    tables = [row[0] for row in cursor.fetchall()]
    if not tables:
        return False
    for table in tables:
        if table in _NOT_USE:
            continue
        if not _TABLE_NAME.match(table):
            return False
        cursor.execute("SAVEPOINT laptop_holds_nothing")
        try:
            cursor.execute('SELECT EXISTS (SELECT 1 FROM "%s" WHERE org_id = %%s)' % table, (org_id,))
            in_use = bool(cursor.fetchone()[0])
            cursor.execute("RELEASE SAVEPOINT laptop_holds_nothing")
        except Exception:
            cursor.execute("ROLLBACK TO SAVEPOINT laptop_holds_nothing")
            logger.warning("[Laptop] could not look at %s for org %s; treating the org as in use",
                           table, org_id, exc_info=True)
            return False
        if in_use:
            return False
    return True


def _take_claim(cursor, code: str, user_id: str) -> Tuple[Optional[str], str, Optional[ClaimError]]:
    """Mark the claim as this person's: (unclaimed_org_id, placeholder_user_id, refusal).

    A refusal is returned, not raised: an exception leaving a pooled
    connection's block is logged as a connection error, and a wrong link is not one.
    """
    cursor.execute(
        "SELECT org_id, placeholder_user_id, claimed_at, claimed_by, "
        "       (code_expires_at IS NULL OR code_expires_at < NOW()) "
        "FROM laptop_claims WHERE code_hash = %s FOR UPDATE",
        (hash_code(code),),
    )
    row = cursor.fetchone()
    if not row:
        return None, "", ClaimError("This claim link is not valid.", 404)
    org_id, placeholder, claimed_at, claimed_by, link_expired = row
    if claimed_at is not None and claimed_by != user_id:
        return None, "", ClaimError("This laptop has already been claimed.", 409)
    if claimed_at is None and link_expired:
        return None, "", ClaimError(
            "This claim link has expired. Run 'aurora claim' on the laptop for a new one.", 410)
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


def _join_unclaimed(cursor, user_id: str, own_org: Optional[str], unclaimed_org: str,
                    placeholder: str = "") -> str:
    """The person joins the unclaimed org as its admin and their empty org goes away."""
    from routes.org_routes import _transfer_user_to_org

    carried = None
    if own_org:
        cursor.execute("SELECT name, slug FROM organizations WHERE id = %s", (own_org,))
        carried = cursor.fetchone()
        _set_org(cursor, own_org)
    _transfer_user_to_org(cursor, user_id, own_org, unclaimed_org, "admin")
    if placeholder and placeholder != user_id:
        # A claim link can have signed someone in as the workspace's first user.
        # The workspace is the claimer's now, so that user leaves it: a browser
        # still signed in as it is refused from its next request on.
        cursor.execute("UPDATE users SET org_id = NULL WHERE id = %s", (placeholder,))
    if carried:
        cursor.execute(
            "UPDATE organizations SET name = %s, slug = %s, updated_at = NOW() WHERE id = %s",
            (carried[0], carried[1], unclaimed_org),
        )
    # The laptop now belongs to a person, so what runs next runs as them.
    _set_org(cursor, unclaimed_org)
    cursor.execute("SET LOCAL myapp.laptop_token_resolve = 'true'")
    cursor.execute("UPDATE laptop_installs SET user_id = %s WHERE org_id = %s", (user_id, unclaimed_org))
    if placeholder:
        # So do the checks it saved while nobody owned it: a check runs as its
        # creator, and a laptop runs commands for its owner only.
        cursor.execute(
            "UPDATE detection_checks SET created_by = %s WHERE org_id = %s AND created_by = %s",
            (user_id, unclaimed_org, placeholder),
        )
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


def _may_claim(user_id: str) -> bool:
    """Whether this person may bring a laptop into the org they are in.

    Adding a laptop is adding a connector, so it takes what `POST /api/laptops`
    takes. A person who is in no org yet has nobody's permission to need: the
    workspace they claim becomes their own.
    """
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT org_id FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        conn.commit()
    if not row or not row[0]:
        return True
    from utils.auth.enforcer import enforce_with_reload
    return bool(enforce_with_reload(user_id, row[0], "connectors", "write"))


def enter(code: str) -> str:
    """A one-time sign-in for the unclaimed workspace behind *code*. Raises ClaimError.

    For someone with no Aurora session. The link from the laptop is the proof,
    as it is for a claim, and it is used up here: one link, one sign-in. What
    comes back is redeemed once, within two minutes, at /api/auth/handoff, and
    signs them in as the workspace's first user. That user has no email yet;
    `keep` gives it one, and until then the workspace still stops on its date.
    """
    code = (code or "").strip()
    if not code or len(code) > 128:
        raise ClaimError("This claim link is not valid.", 404)
    refusal = None
    token = ""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT org_id, placeholder_user_id, claimed_at, "
            "       (code_expires_at IS NULL OR code_expires_at < NOW()) "
            "FROM laptop_claims WHERE code_hash = %s FOR UPDATE",
            (hash_code(code),),
        )
        row = cur.fetchone()
        if not row:
            refusal = ClaimError("This claim link is not valid.", 404)
        elif row[2] is not None:
            refusal = ClaimError(
                "This workspace already belongs to an account. Sign in to that account.", 409)
        elif row[3]:
            refusal = ClaimError(
                "This claim link has expired. Run 'aurora claim' on the laptop for a new one.", 410)
        else:
            cur.execute(
                "UPDATE laptop_claims SET code_expires_at = NOW() - INTERVAL '1 second' WHERE org_id = %s",
                (row[0],),
            )
            token = mint_handoff(cur, row[1])
        conn.commit()
    if refusal:
        raise refusal
    logger.info("[Laptop] a claim link signed someone in to the unclaimed org %s", row[0])
    return token


def unclaimed_of(user_id: str) -> Optional[Dict[str, Any]]:
    """The unclaimed workspace *user_id* is the first user of, or None.

    That user was signed in by a claim link and has no email of their own yet.
    """
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT org_id, expires_at FROM laptop_claims "
            "WHERE placeholder_user_id = %s AND claimed_at IS NULL",
            (user_id,),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {"org_id": row[0], "stops_at": row[1].isoformat() if row[1] else None}


def _is_email(email: str) -> bool:
    """One @ with something before it, a dot inside what follows it, and no whitespace.

    Plain string checks and not a pattern: a pattern for this backtracks, and
    the time it takes on some input grows with the square of its length.
    """
    local, at, domain = email.partition("@")
    if not local or not at or "@" in domain or any(ch.isspace() for ch in email):
        return False
    return "." in domain[1:-1]


def keep(user_id: str, email: Any, password: Any, name: Any = "") -> Dict[str, Any]:
    """Give the first user of an unclaimed workspace an email and a password. Raises ClaimError.

    This is what makes the workspace theirs: it no longer stops on a date, and
    they can sign in again without the laptop. The address is checked the way
    a new account's is (a verification code when this install sends email).
    """
    email = normalize_email(email)
    if not email or len(email) > 255 or not _is_email(email) or email.endswith("@" + PLACEHOLDER_EMAIL_DOMAIN):
        raise ClaimError("Enter an email address.", 400)
    if not isinstance(password, str) or len(password) < 8:
        raise ClaimError("Password must be at least 8 characters.", 400)
    if len(password.encode("utf-8")) > 72:
        raise ClaimError("Password must be 72 bytes or less.", 400)
    name = name.strip()[:255] if isinstance(name, str) else ""
    name = name or email.split("@")[0][:255]
    password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

    refusal = None
    org_id = None
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT org_id FROM laptop_claims "
            "WHERE placeholder_user_id = %s AND claimed_at IS NULL FOR UPDATE",
            (user_id,),
        )
        row = cur.fetchone()
        if not row:
            refusal = ClaimError("There is no unsaved workspace on this account.", 409)
        else:
            org_id = row[0]
            cur.execute("SELECT 1 FROM users WHERE LOWER(email) = %s AND id <> %s", (email, user_id))
            if cur.fetchone():
                refusal = ClaimError(
                    "That email already has an Aurora account. To put this laptop in it: sign in to "
                    "that account, run 'aurora claim' on the laptop, and open the link it prints.", 409)
            else:
                cur.execute(
                    "UPDATE users SET email = %s, password_hash = %s, email_verified = FALSE, "
                    "       name = CASE WHEN %s <> '' THEN %s ELSE name END "
                    "WHERE id = %s",
                    (email, password_hash, name, name, user_id),
                )
                cur.execute(
                    "UPDATE laptop_claims SET claimed_at = NOW(), claimed_by = %s WHERE org_id = %s",
                    (user_id, org_id),
                )
                # "Unclaimed laptop ab12" is no name for a workspace someone kept.
                # The random part stays, so the name and slug are still unique.
                cur.execute(
                    "UPDATE organizations SET name = REPLACE(name, 'Unclaimed laptop ', 'Workspace '), "
                    "       slug = REPLACE(slug, 'unclaimed-', 'workspace-'), updated_at = NOW() "
                    "WHERE id = %s AND name LIKE 'Unclaimed laptop %%'",
                    (org_id,),
                )
        conn.commit()
    if refusal:
        raise refusal
    _state_cache.pop(org_id, None)
    store._resolve_cache.clear()
    try:
        # Sends the code, or marks the address verified when this install sends no email.
        from routes.auth_routes import send_verification_email
        send_verification_email(user_id, email)
    except Exception:
        logger.warning("[Laptop] could not start email verification for the keeper of org %s", org_id,
                       exc_info=True)
    logger.info("[Laptop] the unclaimed org %s was kept by its first user", org_id)
    return {"outcome": "kept", "org_id": org_id, "email": email}


def claim(user_id: str, code: str) -> Dict[str, Any]:
    """Give the unclaimed org behind *code* to *user_id*. Raises ClaimError."""
    code = (code or "").strip()
    if not code or len(code) > 128:
        raise ClaimError("This claim link is not valid.", 404)
    # Before the link is used up: a refusal must leave it for someone who may.
    if unclaimed_of(user_id) is not None:
        raise ClaimError(
            "You are signed in to a workspace that has no email yet. Add an email to keep it "
            "(the notice at the top of Aurora).", 409)
    if not _may_claim(user_id):
        raise ClaimError(
            "Claiming a laptop adds a connector to your organization, and your role cannot add "
            "connectors. Ask an admin or an editor of your organization to open the link.", 403)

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
                    outcome = _join_unclaimed(cur, user_id, old_org, unclaimed_org, placeholder)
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
    # They may have left their own organization: what the workers remember of
    # where their work is saved is that one. After the commit, as every move
    # does; for someone who stayed it is looked up again.
    from utils.auth.stateless_auth import forget_org
    forget_org(user_id)

    _state_cache.pop(unclaimed_org, None)
    store._resolve_cache.clear()
    if outcome == "moved":
        # The laptops reach the same things from a new org, which has no map of them yet.
        from services.laptop import onboarding
        onboarding.want_mapping(user_id, new_org)
    if outcome == "joined":
        try:
            from utils.auth.enforcer import (
                assign_role_to_user, get_user_roles_in_org, remove_role_from_user,
            )
            if old_org:
                for role in get_user_roles_in_org(user_id, old_org):
                    remove_role_from_user(user_id, role, old_org)
            assign_role_to_user(user_id, "admin", unclaimed_org)
            if placeholder and placeholder != user_id:
                for role in get_user_roles_in_org(placeholder, unclaimed_org):
                    remove_role_from_user(placeholder, role, unclaimed_org)
        except Exception:
            logger.error("[Laptop] could not move roles for a claim into org %s", unclaimed_org,
                         exc_info=True)
    return {"outcome": outcome, "org_id": new_org}
