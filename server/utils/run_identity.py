"""Who an audit view names for a run: a person, or Aurora itself.

A background run needs an account for its connectors, permissions and row-level
security, so ``chat_sessions.user_id`` is always a person, even when an alert, a
schedule or a pull request started it. ``chat_sessions.started_by_aurora`` says
which of the two it was. It is written once, when the session is created, and
never from a request: ``ui_state`` can be edited by the chat's owner and is
replaced when a run is continued, so audit views must not read it for this.

A run Aurora started for an alert or an event is also checked as the Aurora team
(``uses_aurora_access``). One that follows instructions somebody wrote is not,
except a run of a monitor Aurora made (``connector_access.run_access``).
"""

from typing import Any, Dict, Optional

AURORA_ID = "aurora"
AURORA_NAME = "Aurora"

# trigger_metadata.source values of runs a person asked for directly. Any other
# source is an alert, a schedule or an event, so a new alert source needs no
# change here. A new way for a person to start a run must be added, or it gets
# Aurora's connector access (test_run_identity lists every place that starts one).
PERSON_SOURCES = (
    "chat", "chat_messages_route", "incident_chat", "text", "teams",
    "slack", "slack_button", "google_chat", "google_chat_button",
    "monitor_request", "continue_investigation",
)

# trigger_metadata.trigger values that are a person's doing. Adding a connector
# starts a discovery: were it Aurora's, anyone who can add one could start a run
# with Aurora's connector access whenever they like.
PERSON_TRIGGERS = ("manual", "new_connector")


def started_by_aurora(trigger_metadata: Optional[Dict[str, Any]]) -> bool:
    """True when nobody asked for this run. A run that doesn't say what started it stays the person's."""
    meta = trigger_metadata or {}
    # Opened by a check or monitor in a run of Aurora's, or started by the agent
    # from inside one.
    if meta.get("by_aurora") is True or meta.get("access_as") == AURORA_ID:
        return True
    source = meta.get("source")
    if not source or source in PERSON_SOURCES or meta.get("trigger") in PERSON_TRIGGERS:
        return False
    # An action is also run by hand; only one with a trigger ran by itself.
    return source != "action" or bool(meta.get("trigger"))


# Runs that follow instructions somebody wrote: an action (monitors included), the
# fixer of a monitor's checks, or a monitor question. With Aurora's access, its author could have it do what
# their own access doesn't allow.
WRITTEN_SOURCES = ("action", "monitor_checks", "monitor_question")

# The run that makes automatic monitors, and the sources a run of a monitor can have. One Aurora made runs with
# Aurora's access although its instructions can be rewritten: the account it runs as is an admin's, who wrote
# nothing (connector_access.run_access reads from the database which monitors those are).
AUTO_MONITORS = "auto_monitors"
MONITOR_RUN_SOURCES = ("action", "monitor_checks")


def uses_aurora_access(trigger_metadata: Optional[Dict[str, Any]]) -> bool:
    """True for Aurora's own runs, except those that follow instructions somebody wrote.

    An incident such a run opens has source "chat", so its investigation doesn't
    get Aurora's access either, whoever the audit log names for it.
    """
    meta = trigger_metadata or {}
    if meta.get("access_as") == AURORA_ID:
        return True
    return started_by_aurora(meta) and meta.get("source") not in PERSON_SOURCES + WRITTEN_SOURCES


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
              AND COALESCE(r.trigger_context->>'trigger', '') NOT IN ('manual', 'new_connector'))
       OR EXISTS (
            SELECT 1 FROM incidents i
            WHERE i.aurora_chat_session_id::text = cs.id AND i.org_id = cs.org_id
              AND i.source_type NOT IN ('chat', 'monitor'))
"""
