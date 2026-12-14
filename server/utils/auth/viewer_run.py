"""Org choices for chats, for who may modify memory, and for who may audit chats.

Unset viewer chat stays on so an upgrade does not lock viewers out. An
explicit false turns it off. Editors and admins can always chat. Memory
edits follow their own switches; admins can always edit memory.

Chat history audit (Monitor → Chat history, and the agent tools that answer
the same questions) is admins only by default; the org can extend it to
editors. Viewers and Slack guests never get it. The same rule decides who may
open another person's chat by id (``may_read_chat``), unless the owner shared
that chat with the org (``CHAT_VISIBILITY_ORG``), which lets any member open
it read-only.
"""

from __future__ import annotations

import logging

from utils.auth import ROLE_ADMIN, ROLE_EDITOR, ROLE_VIEWER
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_CHAT_KEY = "viewer_can_chat"
_MEMORY_KEY = "viewer_can_edit_memory"
_EDITOR_MEMORY_KEY = "editor_can_edit_memory"
_EDITOR_AUDIT_KEY = "editor_can_audit_chats"
_DEFAULT = False


def flag_enabled(raw: object, default: bool) -> bool:
    if raw is None:
        return default
    return str(raw).strip().lower() not in ("false", "0", "no")


def viewer_only(roles: list) -> bool:
    names = {str(role) for role in roles if role}
    # Admin and editor inherit viewer, but they are assigned their own role
    return bool(names) and names.isdisjoint({ROLE_ADMIN, ROLE_EDITOR})


def _org_flag(org_id: str, key: str, default: bool = _DEFAULT) -> bool:
    if not org_id:
        return default
    try:
        from utils.db.connection_pool import db_pool

        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            from utils.auth.stateless_auth import _set_org_rls
            # Celery has no request, so the pool never sets the org on its own.
            _set_org_rls(cur, org_id)
            cur.execute(
                """SELECT preference_value FROM user_preferences
                   WHERE user_id = '__org__' AND org_id = %s AND preference_key = %s""",
                (org_id, key),
            )
            row = cur.fetchone()
        return flag_enabled(row[0] if row else None, default)
    except Exception:
        # A failed read must not grant an edit the org may have turned off.
        logger.exception("Could not read viewer preference %s for org %s", key, sanitize(org_id))
        return False


def org_allows_viewers(org_id: str) -> bool:
    # Unset stays on, so existing viewers do not lose chat on upgrade.
    return _org_flag(org_id, _CHAT_KEY, True)


def org_allows_memory_edits(org_id: str) -> bool:
    return _org_flag(org_id, _MEMORY_KEY)


def org_allows_editor_memory_edits(org_id: str) -> bool:
    # Unset stays on, so existing editors do not lose memory edits.
    return _org_flag(org_id, _EDITOR_MEMORY_KEY, True)


def org_allows_editor_audit(org_id: str) -> bool:
    # Unset means admins only.
    return _org_flag(org_id, _EDITOR_AUDIT_KEY, False)


def may_audit_chats(user_id: str, org_id: str) -> bool:
    """Whether this person may read every user's chats and tool calls in the org.

    The one rule behind the Chat history tab, its API routes and the agent's
    audit tools. Fails closed: no org, no role, a Slack guest or a read error
    all mean no.
    """
    if not user_id or not org_id:
        return False
    try:
        from utils.auth.connector_access import pinned_roles
        from utils.auth.enforcer import get_user_roles_in_org

        # A Slack guest runs under the connector owner's id; never let the
        # owner's role leak to the guest.
        if pinned_roles() is not None:
            return False
        names = {str(role) for role in (get_user_roles_in_org(user_id, org_id) or []) if role}
    except Exception:
        logger.exception("Could not resolve audit access for org %s", sanitize(org_id))
        return False
    if ROLE_ADMIN in names:
        return True
    if ROLE_EDITOR in names:
        return org_allows_editor_audit(org_id)
    return False


# Shown when a chat exists but the caller may not read it (or continue it).
CHAT_ACCESS_DENIED = "You don't have access to this chat. Ask an admin if you need to see it."

# Over chat_sessions ``cs``: whether a chat belongs to an incident (its own link,
# or the RCA session the incident points at), whether it is an action run, and
# whether its owner shared it with the org. Selected with the chat so
# ``may_read_chat`` needs no second query.
CHAT_SCOPE_SQL = """(cs.incident_id IS NOT NULL OR EXISTS (
        SELECT 1 FROM incidents i
        WHERE i.org_id = cs.org_id AND i.aurora_chat_session_id::text = cs.id)) AS incident_linked,
    EXISTS (SELECT 1 FROM action_runs ar
            WHERE ar.org_id = cs.org_id AND ar.chat_session_id = cs.id) AS action_run,
    COALESCE(cs.visibility, 'private') = 'org' AS org_shared"""

# A chat's visibility. NULL in the column is private: every chat stays private
# until someone shares it, so existing rows need no backfill.
CHAT_VISIBILITY_PRIVATE = "private"
CHAT_VISIBILITY_ORG = "org"
CHAT_VISIBILITIES = (CHAT_VISIBILITY_PRIVATE, CHAT_VISIBILITY_ORG)


def may_read_chat(user_id: str, org_id: str, owner_id, incident_linked: bool, action_run: bool,
                  org_shared: bool = False) -> bool:
    """Whether this person may open one chat by its id.

    The owner always may. A chat its owner shared with the org
    (``org_shared``) may be opened by any member with ``chat:read``, viewers
    included, but never by a Slack guest. Otherwise only someone the org lets
    read other people's chats (``may_audit_chats``), except that an incident's
    chats follow the incident (``incidents:read``: the incident page already
    shows them) and an action run's chat follows the action (``actions:read``:
    the actions page lists its runs). Reading is all this grants: sending,
    renaming and deleting stay with the owner. Callers answer 403 on False (a
    missing chat is 404). Fails closed: a failed lookup is a refusal.
    """
    if not user_id or not org_id:
        return False
    if owner_id and owner_id == user_id:
        return True
    try:
        from utils.auth.connector_access import pinned_roles
        from utils.auth.enforcer import enforce_with_reload

        # The caller's org is the one the chat was looked up in, so a shared
        # chat never reaches another org. A Slack guest runs under the
        # connector owner's id and must not inherit the owner's membership.
        if org_shared and pinned_roles() is None and enforce_with_reload(user_id, org_id, "chat", "read"):
            return True
        if incident_linked and enforce_with_reload(user_id, org_id, "incidents", "read"):
            return True
        if action_run and enforce_with_reload(user_id, org_id, "actions", "read"):
            return True
    except Exception:
        logger.exception("Could not resolve chat access for org %s", sanitize(org_id))
        return False
    return may_audit_chats(user_id, org_id)


def may_share_chat(user_id: str, org_id: str, owner_id,
                   visibility: str = CHAT_VISIBILITY_PRIVATE) -> bool:
    """Whether this person may set a chat's ``visibility``.

    The chat's owner may set either value. An org admin may only make someone
    else's chat private (to unshare one the owner can no longer reach): sharing
    widens who sees a chat, which is the owner's call. Editors allowed to audit
    chats may read them but change nothing. Fails closed.
    """
    if not user_id or not org_id:
        return False
    try:
        from utils.auth.connector_access import pinned_roles
        from utils.auth.enforcer import get_user_roles_in_org

        if pinned_roles() is not None:
            return False
        if owner_id and owner_id == user_id:
            return True
        if visibility != CHAT_VISIBILITY_PRIVATE:
            return False
        names = {str(role) for role in (get_user_roles_in_org(user_id, org_id) or []) if role}
    except Exception:
        logger.exception("Could not resolve share access for org %s", sanitize(org_id))
        return False
    return ROLE_ADMIN in names


# Message senders and keys a reader who does not own the chat never gets. The
# saved UI history already leaves the system prompt out; this keeps it (and
# any internal scaffolding) out of a shared view even if a writer adds it.
_INTERNAL_SENDERS = frozenset({"system", "developer"})
_INTERNAL_MESSAGE_FLAGS = ("is_rca_scaffold", "internal", "is_internal")
_INTERNAL_MESSAGE_KEYS = ("system_prompt", "systemPrompt", "llm_context", "llm_context_history")


def messages_for_reader(messages, is_owner: bool) -> list:
    """The chat's messages as this reader may see them.

    The owner gets them unchanged. Anyone else (a shared view, an auditor, an
    incident's reader) gets them without system or internal messages and
    without keys that carry the agent's prompt or LLM context.
    """
    if not isinstance(messages, list):
        return []
    if is_owner:
        return messages
    visible = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if str(msg.get("sender") or msg.get("role") or "").lower() in _INTERNAL_SENDERS:
            continue
        if any(msg.get(flag) for flag in _INTERNAL_MESSAGE_FLAGS):
            continue
        if any(key in msg for key in _INTERNAL_MESSAGE_KEYS):
            msg = {k: v for k, v in msg.items() if k not in _INTERNAL_MESSAGE_KEYS}
        visible.append(msg)
    return visible


def _viewer_allowed(user_id: str, org_id: str, org_flag) -> bool:
    if not user_id or not org_id:
        return _DEFAULT
    from utils.auth.enforcer import get_user_roles_in_org

    roles = get_user_roles_in_org(user_id, org_id) or []
    # No assigned role is not an editor. Chat and Slack have no other gate.
    if not roles:
        return False
    # Editors and admins are not viewers, so the org switch does not apply.
    if not viewer_only(roles):
        return True
    return org_flag(org_id)


def viewer_may_run(user_id: str, org_id: str) -> bool:
    return _viewer_allowed(user_id, org_id, org_allows_viewers)


def viewer_may_edit_memory(user_id: str, org_id: str) -> bool:
    if not user_id or not org_id:
        return False
    from utils.auth.connector_access import pinned_roles
    from utils.auth.enforcer import get_user_roles_in_org

    pinned = pinned_roles()
    # A Slack guest keeps the connector owner's id. The pin is the role to check.
    if pinned is not None:
        roles = pinned
    else:
        roles = get_user_roles_in_org(user_id, org_id)
    names = {str(role) for role in roles if role}
    # Admins stay allowed so an org cannot lock itself out of memory.
    if ROLE_ADMIN in names:
        return True
    # Editors follow their own switch. Viewers follow the other one.
    if ROLE_EDITOR in names:
        return org_allows_editor_memory_edits(org_id)
    if ROLE_VIEWER in names:
        return org_allows_memory_edits(org_id)
    return False


def message_starts_chat(question, data: dict) -> bool:
    """True when this websocket message starts work the viewer switch covers."""
    # An action, an RCA request, or a file with no question still starts a chat.
    return bool(
        question
        or data.get("direct_tool_call")
        or data.get("trigger_action")
        or data.get("trigger_rca")
        or data.get("attachments")
    )


def slack_caller_may_run(org_id: str, user_id: str, *, unlinked: bool = False) -> bool:
    """An Aurora account mentioning Aurora. Guests are decided before this."""
    # No account on this call. The Slack manage toggle is what lets them in.
    if unlinked:
        return False
    return viewer_may_run(user_id, org_id)


def _write_flag(cur, org_id: str, key: str, enabled: bool) -> None:
    cur.execute(
        """INSERT INTO user_preferences (user_id, org_id, preference_key, preference_value)
           VALUES ('__org__', %s, %s, %s)
           ON CONFLICT (user_id, org_id, preference_key)
           DO UPDATE SET preference_value = EXCLUDED.preference_value""",
        (org_id, key, "true" if enabled else "false"),
    )


def save_viewer_run(
    org_id: str,
    user_id: str,
    chat: bool | None = None,
    memory: bool | None = None,
    editor_memory: bool | None = None,
) -> None:
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn:
        with conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, log_prefix="[ViewerRun]")
            # Each switch is stored on its own. Omitting one leaves it as it was.
            if chat is not None:
                _write_flag(cur, org_id, _CHAT_KEY, chat)
            if memory is not None:
                _write_flag(cur, org_id, _MEMORY_KEY, memory)
            if editor_memory is not None:
                _write_flag(cur, org_id, _EDITOR_MEMORY_KEY, editor_memory)
        conn.commit()


def save_editor_audit(org_id: str, user_id: str, editors: bool) -> None:
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn:
        with conn.cursor() as cur:
            set_rls_context(cur, conn, user_id, log_prefix="[ChatAudit]")
            _write_flag(cur, org_id, _EDITOR_AUDIT_KEY, editors)
        conn.commit()
