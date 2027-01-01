"""Which role may use a connector or account, for everyone or one team.

No rows means everyone. A team's rows for a connector replace the everyone
rules for members of that team. A connector the team has not saved still follows everyone.

Aurora is a team of its own (``AURORA_ID``) with no members, used by the runs it
starts itself. It does not follow everyone: a connector it has no rows for is open.
"""

from __future__ import annotations

import contextvars
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterable, Optional

from utils.auth import ROLE_ADMIN, ROLE_EDITOR, ROLE_VIEWER
from utils.log_sanitizer import sanitize
from utils.run_identity import AURORA_ID, AURORA_NAME, AUTO_MONITORS, MONITOR_RUN_SOURCES, uses_aurora_access

logger = logging.getLogger(__name__)

# Postgres undefined_table. A missing table is "no limits yet". Any other
# read error must not look like that, because an empty grant list is unlimited.
_UNDEFINED_TABLE = "42P01"


class GrantLoadError(Exception):
    """A grant read failed for a reason other than a missing table."""


def _missing_relation(exc: BaseException) -> bool:
    current: BaseException | None = exc
    seen = 0
    while current is not None and seen < 5:
        if getattr(current, "pgcode", None) == _UNDEFINED_TABLE:
            return True
        current = current.__cause__
        seen += 1
    return False

# A background chat can pin this so every access_for() in the task uses it.
# Slack senders with no Aurora account are checked as a general viewer, and
# runs Aurora starts itself as the Aurora team.
_ACCESS_OVERRIDE: contextvars.ContextVar[Optional["Access"]] = contextvars.ContextVar(
    "connector_access_override", default=None,
)

# Stored when an admin limits a connector and then grants it to nobody.
# A real role never matches it, so the connector stays closed.
RESTRICTED_MARKER = "*"

CREDENTIAL_WRITE = "write"
CREDENTIAL_READ = "read"
SCOPED_CREDENTIALS = frozenset({CREDENTIAL_WRITE, CREDENTIAL_READ, ""})

ROLES = (ROLE_VIEWER, ROLE_EDITOR, ROLE_ADMIN)


@dataclass(frozen=True)
class Grant:
    connector: str
    scope_id: str
    credential: str
    role: str
    team_id: str = ""


def rule_signature(grants: Iterable[Grant]) -> frozenset:
    return frozenset(
        (g.scope_id, g.credential, g.role) for g in grants if g.role != RESTRICTED_MARKER
    )


def inherits_general(general_rows: Iterable[Grant], limited: bool, grants: Iterable[Grant]) -> bool:
    """A team save that matches everyone should not be stored as an override."""
    general = list(general_rows)
    general_limited = bool(general)
    if not limited and not general_limited:
        return True
    if not limited or not general_limited:
        return False
    return rule_signature(grants) == rule_signature(general)


def is_limited(grants: Iterable[Grant], connector: str) -> bool:
    return any(g.connector == connector for g in grants)


def credentials_for(
    grants: Iterable[Grant],
    connector: str,
    user_roles: Iterable[str],
    scope_id: str = "",
) -> Optional[frozenset]:
    """Credentials this role may use, or None when the connector is not limited.

    An empty set means the connector is limited and this role has no grant.
    scope_id "" asks about the connector as a whole (any scope counts).
    A grant with an empty scope applies to every scope.
    """
    rows = [g for g in grants if g.connector == connector]
    if not rows:
        return None
    roles = set(user_roles)
    matched = []
    for grant in rows:
        if grant.role not in roles:
            continue
        # A whole-connector question is yes if any scope was granted.
        if scope_id and grant.scope_id not in ("", scope_id):
            continue
        matched.append(grant)
    return frozenset(g.credential for g in matched)


def may_use_roles(
    grants: Iterable[Grant], connector: str, user_roles: Iterable[str], scope_id: str = "",
) -> bool:
    creds = credentials_for(grants, connector, user_roles, scope_id)
    return creds is None or bool(creds)


def _role_name(role_arn: str) -> str:
    # The name is the last segment after role/, so a path cannot spoof it.
    marker = ":role/"
    if marker not in role_arn:
        return ""
    return role_arn.split(marker, 1)[1].rsplit("/", 1)[-1]


def _is_setup_read_only_role(role_arn: str) -> bool:
    name = _role_name(role_arn)
    # CloudFormation uses AuroraReadOnly-${StackName}. Older setups use AuroraReadOnlyRole.
    return name == "AuroraReadOnlyRole" or name.startswith("AuroraReadOnly-")


def _drop_session_policy_for_read_only_role(role_arn: str, use_session_policy: bool):
    # A session policy can only remove permissions, so it hides reads the role already has.
    if use_session_policy and _is_setup_read_only_role(role_arn):
        return role_arn, False
    return role_arn, use_session_policy


def select_aws_role(conn: dict, creds: Optional[frozenset], ask_mode: bool):
    """Which role ARN to assume, and whether to add a read-only session policy.

    Returns (role_arn, use_session_policy). role_arn None means this account
    is off limits for the caller. creds None means the connector is not limited,
    so the chat mode decides, which is the previous behavior.
    """
    write = conn.get("role_arn")
    read = conn.get("read_only_role_arn")
    if not write:
        return None, False
    # Not limited: Ask mode prefers the read-only role, and otherwise uses a
    # session policy unless role_arn is the setup's read-only role.
    if creds is None:
        if ask_mode and read:
            return read, False
        return _drop_session_policy_for_read_only_role(write, ask_mode)
    if not creds:
        return None, False
    # A read grant never assumes a separate modify role, including in Agent mode.
    if CREDENTIAL_WRITE not in creds:
        if read:
            return read, False
        return _drop_session_policy_for_read_only_role(write, True)
    # Write grant. Ask mode still prefers the read-only role, and otherwise
    # intersects the modify role with a read-only session policy.
    if ask_mode:
        if read:
            return read, False
        return _drop_session_policy_for_read_only_role(write, True)
    return write, False


def gcp_token_mode(creds: Optional[frozenset], chat_mode: str) -> Optional[str]:
    """SA selection for GCP. None keeps the chat mode. "ask" forces the
    read-only service account. "deny" means this role has no grant.
    """
    if creds is None:
        return None
    if not creds:
        return "deny"
    # Read-only grant: never hand out the modify service account.
    if CREDENTIAL_WRITE not in creds:
        return "ask"
    return chat_mode if chat_mode in ("ask", "agent") else None


def _roles_for(user_id: str) -> list:
    from utils.auth.enforcer import get_user_roles_in_org
    from utils.auth.stateless_auth import get_org_id_for_user

    org_id = get_org_id_for_user(user_id)
    if not org_id:
        return []
    try:
        return list(get_user_roles_in_org(user_id, org_id) or [])
    except Exception:
        logger.warning("Connector access role lookup failed for user %s", sanitize(user_id))
        return []


def load_grants(user_id: str) -> list:
    """Grants for the caller's org. Empty when nothing is limited.

    A missing table stays open so a fresh database cannot take every connector
    offline. Any other read error raises, and the caller denies access.
    """
    from utils.auth.stateless_auth import get_org_id_for_user, set_rls_context
    from utils.db.connection_pool import db_pool

    org_id = get_org_id_for_user(user_id)
    if not org_id:
        return []
    try:
        with db_pool.get_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[ConnectorAccess]")
                cur.execute(
                    """SELECT connector, scope_id, credential, role
                         FROM org_connector_access
                        WHERE org_id = %s AND team_id = ''""",
                    (org_id,),
                )
                return [Grant(r[0], r[1] or "", r[2] or "", r[3]) for r in cur.fetchall()]
    except GrantLoadError:
        raise
    except Exception as exc:
        if _missing_relation(exc):
            logger.warning("Connector access table is missing for user %s", sanitize(user_id))
            return []
        logger.warning("Connector access load failed for user %s", sanitize(user_id))
        raise GrantLoadError("connector access load failed") from exc


class Access:
    """One user's grants, loaded once per tool build."""

    # True in a run where no person's role may count, not even that of the account it runs as (role_account).
    nobody = False

    def __init__(
        self,
        grants: list,
        roles: list,
        team_rules: list | None = None,
        team_ids: Iterable[str] | None = None,
        unavailable: bool = False,
    ):
        self.grants = grants
        self.roles = roles
        self.team_rules = list(team_rules or [])
        self.team_ids = set(team_ids or [])
        # A failed read. Empty grants mean unlimited, so this has to be separate.
        self.unavailable = unavailable

    @property
    def is_aurora(self) -> bool:
        return AURORA_ID in self.team_ids

    def credentials(self, connector: str, scope_id: str = "") -> Optional[frozenset]:
        if self.unavailable:
            return frozenset()
        # Saved team rows replace the everyone rules for that connector.
        override = [g for g in self.team_rules if g.connector == connector and g.team_id in self.team_ids]
        if override:
            return credentials_for(override, connector, self.roles, scope_id)
        if not is_limited(self.grants, connector):
            return None
        return credentials_for(self.grants, connector, self.roles, scope_id)

    def may_use(self, connector: str, scope_id: str = "") -> bool:
        creds = self.credentials(connector, scope_id)
        return creds is None or bool(creds)

    def checked_as(self, team_names: dict | None = None) -> str:
        """'general viewer' with no team, or 'Database viewer' for a team member."""
        if self.is_aurora:
            return AURORA_NAME
        role = _role_phrase(self.roles)
        names = team_names or {}
        # The label is who they are, even when this connector still follows everyone.
        mine = sorted(self.team_ids)
        if mine:
            team = names.get(mine[0]) or "your team"
            return f"{team} {role}".strip()
        if not role:
            return ""
        return f"general {role}"

    def revision(self) -> str:
        # Such a run has fewer tools, so its list must not be shared with one that has the same grants.
        return self._grants_revision() + ("|nobody" if self.nobody else "")

    def _grants_revision(self) -> str:
        if self.unavailable:
            return "unavailable"
        role_part = "open" if not self.grants else ",".join(sorted(
            f"{g.connector}/{g.scope_id}/{g.credential}/{g.role}" for g in self.grants
        ))
        team_part = ",".join(sorted(self.team_ids)) + ":" + ",".join(sorted(
            f"{g.team_id}/{g.connector}/{g.scope_id}/{g.credential}/{g.role}" for g in self.team_rules
        ))
        # A role change has to miss the tool cache even when the grants did not change.
        return f"{role_part}|{team_part}|roles={','.join(sorted(self.roles))}"


def load_team_rules(user_id: str) -> tuple:
    """(team ids this user belongs to, that team's connector rules).

    A missing table means no team overrides. Any other failure raises so a
    member of a stricter team does not fall back to the everyone rules.
    """
    from utils.auth.stateless_auth import get_org_id_for_user, set_rls_context
    from utils.db.connection_pool import db_pool

    org_id = get_org_id_for_user(user_id)
    if not org_id:
        return set(), []
    try:
        with db_pool.get_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[TeamAccess]")
                cur.execute(
                    """SELECT team_id FROM org_team_members
                        WHERE org_id = %s AND user_id = %s""",
                    (org_id, user_id),
                )
                mine = {row[0] for row in cur.fetchall()}
                if not mine:
                    return set(), []
                cur.execute(
                    """SELECT team_id, connector, scope_id, credential, role
                         FROM org_connector_access
                        WHERE org_id = %s AND team_id = ANY(%s)""",
                    (org_id, list(mine)),
                )
                grants = [Grant(r[1], r[2] or "", r[3] or "", r[4], r[0]) for r in cur.fetchall()]
                return mine, grants
    except GrantLoadError:
        raise
    except Exception as exc:
        if _missing_relation(exc):
            logger.warning("Team access table is missing for user %s", sanitize(user_id))
            return set(), []
        logger.warning("Team access load failed for user %s", sanitize(user_id))
        raise GrantLoadError("team access load failed") from exc


def load_team_grants(user_id: str, team_id: str) -> list:
    """Rules saved for one team. Empty when that team has not overridden anything."""
    from utils.auth.stateless_auth import get_org_id_for_user, set_rls_context
    from utils.db.connection_pool import db_pool

    org_id = get_org_id_for_user(user_id)
    if not org_id or not team_id:
        return []
    try:
        with db_pool.get_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[TeamAccess]")
                cur.execute(
                    """SELECT connector, scope_id, credential, role
                         FROM org_connector_access
                        WHERE org_id = %s AND team_id = %s""",
                    (org_id, team_id),
                )
                return [Grant(r[0], r[1] or "", r[2] or "", r[3], team_id) for r in cur.fetchall()]
    except GrantLoadError:
        raise
    except Exception as exc:
        if _missing_relation(exc):
            logger.warning("Team grant table is missing for user %s", sanitize(user_id))
            return []
        logger.warning("Team grant load failed for user %s", sanitize(user_id))
        raise GrantLoadError("team grant load failed") from exc


def forget_scopes(cur, org_id: str, connector: str, scope_ids, user_id: str) -> int:
    """Delete the rules for scopes that no longer exist, in the caller's transaction.
    Returns how many were deleted.

    An audience whose last rule this was keeps a restricted marker: with no row at
    all it would follow everyone again, and could reach the scopes that are left."""
    cur.execute(
        """DELETE FROM org_connector_access
            WHERE org_id = %s AND connector = %s AND scope_id = ANY(%s)
        RETURNING team_id""",
        (org_id, connector, list(scope_ids)),
    )
    deleted = cur.fetchall()
    for team_id in sorted({row[0] for row in deleted}):
        cur.execute(
            "SELECT 1 FROM org_connector_access WHERE org_id = %s AND connector = %s AND team_id = %s LIMIT 1",
            (org_id, connector, team_id),
        )
        if cur.fetchone() is None:
            cur.execute(
                """INSERT INTO org_connector_access
                       (org_id, team_id, connector, scope_id, credential, role, updated_by)
                   VALUES (%s, %s, %s, '', '', %s, %s)""",
                (org_id, team_id, connector, RESTRICTED_MARKER, user_id),
            )
    return len(deleted)


def push_connector_access(access: "Access"):
    """Use this Access for every check on the current task. Pair with pop."""
    return _ACCESS_OVERRIDE.set(access)


def pop_connector_access(token) -> None:
    _ACCESS_OVERRIDE.reset(token)


def pinned_roles() -> list | None:
    """A Slack guest's roles, or None when this task uses the real user.

    Also None for Aurora's own runs: only their connectors differ, and memory
    and audit checks keep using the account the run belongs to.
    """
    override = _ACCESS_OVERRIDE.get()
    if override is None or override.is_aurora:
        return None
    return list(override.roles)


def pinned_access() -> Optional["Access"]:
    """The pin itself, for work handed to a thread of its own, which starts without it. None when nothing is pinned."""
    return _ACCESS_OVERRIDE.get()


def role_account(user_id: str) -> str:
    """Whose role decides what this task may audit and whether it may change memory, or "" for nobody's.

    The account it runs as, except in a run a person asked Aurora for (that person), and in one that makes
    automatic monitors or is a run of one: an admin owns it, and nobody is asking."""
    return "" if nobody_is_behind() else pinned_asker() or user_id


def nobody_is_behind() -> bool:
    """Whether this is a run in which nothing of the account it runs as may count: no role, no laptop, no login."""
    override = _ACCESS_OVERRIDE.get()
    return override is not None and override.nobody


@contextmanager
def pin_sender_access(user_id: str, access_as: str | None):
    """Re-apply a Slack guest pin in a task that did not inherit it."""
    # The collector is a new process, so the chat's pin is gone.
    if access_as != "general_viewer":
        yield
        return
    token = push_connector_access(general_viewer_access(user_id))
    try:
        yield
    finally:
        pop_connector_access(token)


def aurora_access(user_id: str) -> "Access":
    """What Aurora may use when it starts a run: everything an admin has not limited for it."""
    try:
        rules = load_team_grants(user_id, AURORA_ID)
    except GrantLoadError:
        return Access([], [ROLE_ADMIN], [], [AURORA_ID], unavailable=True)
    return Access([], [ROLE_ADMIN], rules, [AURORA_ID])


_NO_SUCH_SCOPE = "\0"


class _Both(Access):
    """Aurora's access, less what the person who asked for the run may not use themselves."""

    def __init__(self, aurora: Access, asker: Access, asked_by: str):
        super().__init__(aurora.grants, aurora.roles, aurora.team_rules, aurora.team_ids,
                         aurora.unavailable or asker.unavailable)
        self._aurora, self._asker = aurora, asker
        # Passed on to a run this one starts (pinned_asker), which is held to the same.
        self.asked_by = asked_by

    def credentials(self, connector: str, scope_id: str = "") -> Optional[frozenset]:
        if self.unavailable:
            return frozenset()
        mine, theirs = self._aurora.credentials(connector, scope_id), self._asker.credentials(connector, scope_id)
        # None is "not limited": the other side's answer stands.
        if mine is None or theirs is None:
            return theirs if mine is None else mine
        return mine & theirs

    def scopes(self, connector: str) -> Optional[list]:
        if self.unavailable:
            return []
        mine, theirs = granted_scopes(self._aurora, connector), granted_scopes(self._asker, connector)
        if mine is None or theirs is None:
            return theirs if mine is None else mine
        # Each scope either names, kept when the two share a credential for it. "" is every scope: it is
        # asked about under a name no grant has, which only a grant for every scope answers.
        return [scope for scope in dict.fromkeys(mine + theirs)
                if self.credentials(connector, scope or _NO_SUCH_SCOPE) != frozenset()]

    def _grants_revision(self) -> str:
        # With the asker: two people with the same grants do not have the same laptops.
        return "unavailable" if self.unavailable else "%s&%s&%s" % (
            self._aurora.revision(), self._asker.revision(), self.asked_by)


def granted_scopes(access: Access, connector: str) -> Optional[list]:
    """Scope ids this access holds for the connector ("" is every scope), or None when it is not limited."""
    if isinstance(access, _Both):
        return access.scopes(connector)
    if access.credentials(connector) is None:
        return None
    override = [g for g in access.team_rules if g.connector == connector and g.team_id in access.team_ids]
    rows = override or [g for g in access.grants if g.connector == connector]
    roles = set(access.roles)
    return [g.scope_id for g in rows if g.role in roles]


def _own_access(user_id: str) -> Access:
    """This user's own grants, whatever is pinned."""
    try:
        grants = load_grants(user_id)
        team_ids, team_rules = load_team_rules(user_id)
    except GrantLoadError:
        # Empty grants mean unlimited. A failed read has to deny instead.
        logger.warning("Connector access unavailable; denying connectors for user %s", sanitize(user_id))
        return Access([], [], unavailable=True)
    # Role lookup only matters once an admin has limited something.
    roles = _roles_for(user_id) if grants or team_rules else []
    return Access(grants, roles, team_rules, team_ids)


def pinned_asker() -> str:
    """Who asked for the run of Aurora's that is going, or "" when nobody did."""
    return "" if nobody_is_behind() else _held_to()


def _held_to() -> str:
    """Whose access limits this run, whether or not they asked for it."""
    return str(getattr(_ACCESS_OVERRIDE.get(), "asked_by", "") or "")


def aurora_run_marks() -> dict:
    """What a run started from inside a run of Aurora's carries in its metadata. It is a new
    process, where nothing is pinned: these have run_access decide the same for it."""
    asker = _held_to()
    return {"access_as": AURORA_ID, **({"asked_by": asker} if asker else {}),
            **({"nobody": True} if nobody_is_behind() else {})}


def saved_run_marks(metadata: dict | None) -> dict:
    """The access marks trigger_rca kept on an incident, for the metadata of a run that carries its investigation on."""
    saved = metadata if isinstance(metadata, dict) else {}
    if saved.get("access_as") == "general_viewer":
        return {"access_as": "general_viewer"}
    if saved.get("access_as") != AURORA_ID:
        return {}
    return {key: saved[key] for key in ("access_as", "asked_by", "nobody") if saved.get(key)}


def running_as_aurora() -> bool:
    override = _ACCESS_OVERRIDE.get()
    return override is not None and override.is_aurora


def _nobodys(access: "Access") -> "Access":
    access.nobody = True
    return access


def _made_by_aurora(user_id: str, action_id: str) -> Optional[bool]:
    """Whether Aurora made this monitor, of a system or of a part of one. None when that cannot be read."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(cur, conn, user_id, log_prefix="[MonitorAccess]")
            if not org_id:
                return None
            cur.execute("SELECT 1 FROM auto_monitors WHERE org_id = %s AND kind = 'monitor' AND action_id::text = %s",
                        (org_id, str(action_id)))
            return cur.fetchone() is not None
    except Exception:
        logger.exception("Could not read who made the monitor of a run of user %s", sanitize(user_id))
        return None


def _monitor_access(user_id: str, meta: dict) -> Optional["Access"]:
    """Aurora's access for every run of a monitor Aurora made, None for any other run.

    An admin owns such a monitor only because something has to: the person it was made for, and an editor who
    rewrites what it says, must not read with that admin's access. Whoever made it is read from the database on
    each run, never from the metadata or the action, which an editor can change."""
    if meta.get("source") not in MONITOR_RUN_SOURCES or not meta.get("action_id"):
        return None
    made = _made_by_aurora(user_id, meta["action_id"])
    if made is None:
        # Unknown: only what both Aurora and the owner may use, so neither kind of monitor reads more than it should.
        return _nobodys(_Both(aurora_access(user_id), _own_access(user_id), user_id))
    return _nobodys(aurora_access(user_id)) if made else None


def run_access(user_id: str, trigger_metadata: dict | None) -> Optional["Access"]:
    """The Access to pin for a background run: a Slack guest's, Aurora's, or None for the user's own."""
    if (trigger_metadata or {}).get("access_as") == "general_viewer":
        return general_viewer_access(user_id)
    if not uses_aurora_access(trigger_metadata):
        return _monitor_access(user_id, trigger_metadata or {})
    # A run of Aurora's that a person asked for (asked_by, written by the server) reads nothing that
    # person may not: else anyone who can ask could read with Aurora's access whenever they like.
    meta = trigger_metadata or {}
    asker = str(meta.get("asked_by") or "")
    # Passed on by aurora_run_marks. It only ever takes away, so it needs no proof.
    nobody = meta.get("nobody") is True or (meta.get("source") == AUTO_MONITORS and not asker)
    access = _asked_access(user_id, asker) if asker else aurora_access(user_id)
    return _nobodys(access) if nobody else access


def _asked_access(user_id: str, asker: str) -> "Access":
    """What both Aurora and *asker* may use."""
    from utils.auth.stateless_auth import get_org_id_for_user

    # Someone who left since has no grants to read, which would look like "not limited": nothing is allowed then.
    # The same when neither organization can be read: two unknowns are not one organization.
    org_id = get_org_id_for_user(user_id)
    theirs = (_own_access(asker) if org_id and get_org_id_for_user(asker, fresh=True) == org_id
              else Access([], [], unavailable=True))
    return _Both(aurora_access(user_id), theirs, asker)


@contextmanager
def pin_run_access(user_id: str, trigger_metadata: dict | None):
    access = run_access(user_id, trigger_metadata)
    if access is None:
        yield
        return
    token = push_connector_access(access)
    try:
        yield
    finally:
        pop_connector_access(token)


def connector_access_cache_token() -> str:
    """Empty for a normal user. The override's revision when one is pinned."""
    override = _ACCESS_OVERRIDE.get()
    if override is None:
        return ""
    return override.revision()


def general_viewer_access(user_id: str) -> "Access":
    """Org-wide viewer grants and no team. The workspace user's org supplies the rows."""
    try:
        return Access(load_grants(user_id), [ROLE_VIEWER])
    except GrantLoadError:
        return Access([], [ROLE_VIEWER], unavailable=True)


_ACCESS_PASS: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "connector_access_pass", default=None
)


@contextmanager
def reuse_access_for_user():
    """Load Access once for the may_use calls inside this pass."""
    # An outer pass already covers the nested call.
    if _ACCESS_PASS.get() is not None:
        yield
        return
    token = _ACCESS_PASS.set({})
    try:
        yield
    finally:
        _ACCESS_PASS.reset(token)


def access_for(user_id: str) -> Access:
    # Pinned by a Slack chat for someone with no Aurora account.
    override = _ACCESS_OVERRIDE.get()
    if override is not None:
        return override
    cache = _ACCESS_PASS.get()
    # One skill pass asks for the same user many times.
    if cache is not None and user_id in cache:
        return cache[user_id]
    access = _own_access(user_id)
    if cache is not None:
        cache[user_id] = access
    return access


def _role_phrase(roles: Iterable[str]) -> str:
    have = set(roles)
    known = [role for role in ROLES if role in have]
    # One org role is the normal case.
    if len(known) == 1:
        return known[0]
    # More than one assigned role is named together.
    if known:
        return " and ".join(known)
    return ""


def denial_message(connector: str, audience: str) -> str:
    """What the tool tells the model when this caller cannot use the connector."""
    who = f" as {_article(audience)} {audience}" if audience else ""
    subject = "Aurora doesn't" if audience == AURORA_NAME else "You don't"
    if audience == AURORA_NAME:
        who = " when it runs by itself"
    return (
        f"{subject} have access to {connector}{who}. "
        "Ask an admin to change this permission in org Settings, on the Access tab."
    )


def _team_names(user_id: str, team_ids: set) -> dict:
    from utils.auth.stateless_auth import get_org_id_for_user, set_rls_context
    from utils.db.connection_pool import db_pool

    org_id = get_org_id_for_user(user_id)
    if not org_id or not team_ids:
        return {}
    try:
        with db_pool.get_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[TeamAccess]")
                cur.execute(
                    "SELECT id, name FROM org_teams WHERE org_id = %s AND id = ANY(%s)",
                    (org_id, list(team_ids)),
                )
                return {row[0]: row[1] for row in cur.fetchall() if row[1]}
    except Exception:
        logger.warning("Team name lookup failed during connector denial")
        return {}


def _article(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


def describe_caller(user_id: str) -> str:
    """This person's Aurora level and team, for the prompt."""
    override = _ACCESS_OVERRIDE.get()
    if running_as_aurora():
        return "Aurora started this run by itself. No person is asking."
    # A Slack guest keeps the connector owner's id. The pin is who they are.
    if override is not None:
        level = _role_phrase(override.roles) or "viewer"
        return _caller_line(level, [], guest=True)
    if not user_id:
        return ""
    from utils.auth.enforcer import get_user_roles_in_org
    from utils.auth.stateless_auth import get_org_id_for_user

    org_id = get_org_id_for_user(user_id)
    if not org_id:
        return ""
    level = _role_phrase(get_user_roles_in_org(user_id, org_id))
    if not level:
        return ""
    try:
        team_ids, _rules = load_team_rules(user_id)
    except GrantLoadError:
        team_ids = set()
    names = sorted(_team_names(user_id, team_ids).values()) if team_ids else []
    return _caller_line(level, names, guest=False)


def _caller_line(level: str, teams: list, *, guest: bool) -> str:
    if guest:
        place = f"a general {level} with no Aurora account and no team"
    elif len(teams) == 1:
        place = f"{_article(level)} {level} on the {teams[0]} team"
    elif teams:
        listed = ", ".join(teams[:-1]) + " and " + teams[-1]
        place = f"{_article(level)} {level} on the {listed} teams"
    else:
        place = f"{_article(level)} {level} with no team"
    return (
        f"The person asking is {place}. "
        "If they ask their role, answer with this level and team. "
        "A job title in memory is not their role."
    )


def denial_text(user_id: str, connector: str) -> str:
    access = access_for(user_id)
    if pinned_asker():
        # Either side of the overlap may be what refused it, so it names neither as the cause.
        return (f"This run may not use {connector}: it reads only what both Aurora and the person it runs for "
                "may use. An admin can change either permission in org Settings, on the Access tab.")
    names = _team_names(user_id, access.team_ids) if access.team_ids else {}
    return denial_message(connector, access.checked_as(names))


def may_use(user_id: str, connector: str, scope_id: str = "") -> bool:
    return access_for(user_id).may_use(connector, scope_id)


def credentials_for_user(user_id: str, connector: str, scope_id: str = "") -> Optional[frozenset]:
    return access_for(user_id).credentials(connector, scope_id)
