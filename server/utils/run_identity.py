"""Who an audit view names for a run: a person, or Aurora itself.

A background run needs an account for its connectors, permissions and row-level
security, so ``chat_sessions.user_id`` is always a person, even when an alert, a
schedule or a pull request started it. ``chat_sessions.started_by_aurora`` says
which of the two it was. It is written once, when the session is created, and
never from a request: ``ui_state`` can be edited by the chat's owner and is
replaced when a run is continued, so audit views must not read it for this.

This changes what is recorded and shown, not what a run may access.
"""

from typing import Any, Dict, Optional

AURORA_ID = "aurora"
AURORA_NAME = "Aurora"

# trigger_metadata.source values of runs a person asked for directly. Any other
# source is an alert, a schedule or an event, so a new alert source needs no
# change here. A new way for a person to start a run must be added.
PERSON_SOURCES = (
    "chat", "chat_messages_route", "incident_chat", "text", "teams",
    "slack", "slack_button", "google_chat", "google_chat_button",
    "monitor_request", "continue_investigation",
)


def started_by_aurora(trigger_metadata: Optional[Dict[str, Any]]) -> bool:
    """True when nobody asked for this run. A run that doesn't say what started it stays the person's."""
    meta = trigger_metadata or {}
    # Set by trigger_rca for an investigation that Aurora's own run opened.
    if meta.get("by_aurora") is True:
        return True
    source = meta.get("source")
    if not source or source in PERSON_SOURCES or meta.get("trigger") == "manual":
        return False
    # An action is also run by hand; only one with a trigger ran by itself.
    return source != "action" or bool(meta.get("trigger"))


def session_is_auroras(cursor, session_id: Optional[str]) -> bool:
    """Whether Aurora started this session by itself. An unknown session is a person's."""
    if not session_id:
        return False
    cursor.execute("SELECT started_by_aurora FROM chat_sessions WHERE id = %s", (session_id,))
    row = cursor.fetchone()
    return bool(row and row[0] is True)


# Sessions made before the column existed. Only records the server writes count:
# what started an action is on its run, what opened an incident on the incident.
# ``ui_state`` can be edited by the chat's owner, so a run that only says there
# what started it (a pull request review, a prediscovery) stays the person's, and
# so do a postmortem and a monitor's incident, which don't say.
BACKFILL_SQL = """
    UPDATE chat_sessions cs SET started_by_aurora = TRUE
    WHERE EXISTS (
            SELECT 1 FROM action_runs r
            WHERE r.chat_session_id = cs.id AND r.org_id = cs.org_id
              AND COALESCE(r.trigger_context->>'source', '') NOT IN ('', 'postmortem_generation')
              AND r.trigger_context->>'trigger' IS DISTINCT FROM 'manual')
       OR EXISTS (
            SELECT 1 FROM incidents i
            WHERE i.aurora_chat_session_id::text = cs.id AND i.org_id = cs.org_id
              AND i.source_type NOT IN ('chat', 'monitor'))
"""
