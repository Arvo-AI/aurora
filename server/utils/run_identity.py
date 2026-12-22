"""Who an audit view names for a run: a person, or Aurora itself.

A background run needs an account for its connectors, permissions and row-level
security, so ``chat_sessions.user_id`` is always a person, even when an alert, a
schedule or a pull request started it. ``chat_sessions.started_by_aurora`` says
which of the two it was. It is written once, when the session is created, and
never from a request: ``ui_state`` can be edited by the chat's owner and is
replaced when a run is continued, so audit views must not read it for this.

The same rule decides whose connector access a run uses: a run Aurora started is
checked as the Aurora team (``connector_access.aurora_access``).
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


def started_by_aurora(trigger_metadata: Optional[Dict[str, Any]]) -> bool:
    """True when nobody asked for this run. A run that doesn't say what started it stays the person's."""
    meta = trigger_metadata or {}
    # Started by the agent from inside one of Aurora's own runs.
    if meta.get("access_as") == AURORA_ID:
        return True
    source = meta.get("source")
    if not source or source in PERSON_SOURCES or meta.get("trigger") == "manual":
        return False
    # An action is also run by hand; only one with a trigger ran by itself.
    return source != "action" or bool(meta.get("trigger"))


_PERSON_LIST = ", ".join(f"'{s}'" for s in PERSON_SOURCES)  # constants, never input
_META = "cs.ui_state->'triggerMetadata'"

# The same rule for sessions made before the column existed. What started an
# action is on its run; a postmortem's run doesn't say, so it stays the person's.
BACKFILL_SQL = f"""
    UPDATE chat_sessions cs SET started_by_aurora = TRUE
    WHERE cs.ui_state->>'isBackground' = 'true'
      AND COALESCE({_META}->>'source', '') <> ''
      AND {_META}->>'source' NOT IN ({_PERSON_LIST})
      AND COALESCE({_META}->>'trigger', '') <> 'manual'
      AND ({_META}->>'source' <> 'action' OR EXISTS (
          SELECT 1 FROM action_runs r
          WHERE r.chat_session_id = cs.id
            AND COALESCE(r.trigger_context->>'source', '') NOT IN ('', 'postmortem_generation')))
"""
