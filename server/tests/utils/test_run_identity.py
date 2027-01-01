"""Runs nobody asked for are Aurora's; anything a person asked for stays theirs."""

import json
import re
import uuid
from pathlib import Path

import pytest

from utils.run_identity import BACKFILL_SQL, PERSON_SOURCES, started_by_aurora

CASES = [
    # (trigger metadata, started by Aurora)
    ({"source": "change_gating"}, True),
    ({"source": "grafana"}, True),
    ({"source": "a_future_alert_source"}, True),
    ({"source": "team_routing"}, True),
    ({"source": "prediscovery", "trigger": "scheduled"}, True),
    ({"source": "prediscovery", "trigger": "manual"}, False),
    ({"source": "prediscovery", "trigger": "new_connector"}, False),
    # The run that makes monitors is Aurora's, asked for or not: it runs as an admin the asker may not be.
    ({"source": "auto_monitors", "trigger": "discovery"}, True),
    ({"source": "auto_monitors", "trigger": "asked"}, True),
    ({"source": "monitor_checks"}, True),                # a check's fixer
    ({"source": "monitor_question", "trigger": "schedule"}, True),
    ({"source": "monitor_question", "trigger": "manual"}, False),
    ({"source": "action", "trigger": "schedule"}, True),
    ({"source": "action", "trigger": "on_incident"}, True),
    ({"source": "action"}, False),                       # Run now
    ({"source": "action", "trigger": "manual"}, False),
    ({"source": "action", "trigger": "new_connector"}, False),   # the scan after a discovery
    ({"source": "chat", "by_aurora": True}, True),       # a check or monitor found it
    ({}, False),
    *(({"source": s}, False) for s in PERSON_SOURCES),
]


@pytest.mark.parametrize("meta, expected", CASES)
def test_rule(meta, expected):
    assert started_by_aurora(meta) is expected


def test_a_run_started_inside_auroras_own_run_is_auroras():
    assert started_by_aurora({"source": "chat", "access_as": "aurora"}) is True
    assert started_by_aurora({"source": "slack", "access_as": "general_viewer"}) is False


# Every file that starts a background run. One missing from PERSON_SOURCES would
# run a person's request with Aurora's connector access, so a new file here means:
# check that started_by_aurora() is right for the metadata it sends, then add it.
REVIEWED_STARTERS = {
    "chat/backend/agent/tools/trigger_rca_tool.py",
    "chat/background/continuation.py",
    "chat/background/prediscovery_task.py",
    "chat/background/rca_dispatch.py",
    "routes/chat_routes.py",
    "routes/google_chat/google_chat_events.py",
    "routes/google_chat/google_chat_events_helpers.py",
    "routes/incidents_routes.py",
    "routes/netdata/tasks.py",
    "routes/slack/slack_events.py",
    "routes/slack/slack_events_helpers.py",
    "routes/teams/teams_events_helpers.py",
    "routes/text_inbound.py",
    "services/actions/executor.py",
    "services/actions/monitor_checks.py",
    "services/actions/postmortem_action.py",
    "services/detection/chat_intake.py",
    "services/detection/questions.py",
    "services/detection/requests.py",
    "tasks/change_gating.py",
    "utils/notifications/team_routing.py",
    "utils/notifications/text_turns.py",
}


def test_every_place_that_starts_a_run_was_reviewed():
    root = Path(__file__).resolve().parents[2]
    starts = re.compile(r"run_background_chat\.(delay|apply)|(?<!def )create_background_chat_session\(")
    found = {
        str(path.relative_to(root)) for path in root.rglob("*.py")
        if "tests" not in path.relative_to(root).parts and starts.search(path.read_text(errors="ignore"))
    }
    assert found == REVIEWED_STARTERS


def test_no_metadata_is_the_person():
    assert started_by_aurora(None) is False


@pytest.fixture
def cur(db_session):
    """Temporary tables that shadow the real ones; nothing is kept."""
    with db_session.cursor() as cursor:
        cursor.execute("""
            CREATE TEMP TABLE chat_sessions (
                id text, org_id text DEFAULT 'o1', ui_state jsonb,
                started_by_aurora boolean NOT NULL DEFAULT false);
            CREATE TEMP TABLE action_runs (chat_session_id text, org_id text, trigger_context jsonb);
            CREATE TEMP TABLE incidents (aurora_chat_session_id uuid, org_id text, source_type text);
        """)
        yield cursor


def test_backfill_uses_only_what_the_server_recorded(cur):
    expected = {}

    def session(by_aurora, claims="grafana"):
        sid = str(uuid.uuid4())
        expected[sid] = by_aurora
        # What ui_state claims must not matter: the chat's owner can edit it.
        cur.execute("INSERT INTO chat_sessions (id, ui_state) VALUES (%s, %s)", (
            sid, json.dumps({"isBackground": True, "triggerMetadata": {"source": claims}})))
        return sid

    def action_run(sid, trigger, org="o1"):
        cur.execute("INSERT INTO action_runs VALUES (%s, %s, %s)", (sid, org, json.dumps(trigger)))

    def incident(sid, source, org="o1"):
        cur.execute("INSERT INTO incidents VALUES (%s, %s, %s)", (sid, org, source))

    session(False)                                                     # nothing but the claim
    session(False, claims="postmortem_generation")
    action_run(session(True, claims="chat"), {"source": "schedule"})
    action_run(session(True), {"source": "on_incident"})
    action_run(session(False), {})                                     # Run now
    action_run(session(False), {"source": "postmortem_generation"})
    action_run(session(True), {"source": "prediscovery", "trigger": "scheduled"})
    action_run(session(False), {"source": "prediscovery", "trigger": "manual"})
    action_run(session(False), {"source": "prediscovery", "trigger": "new_connector"})
    action_run(session(False), {"source": "schedule"}, org="o2")
    incident(session(True, claims="chat"), "grafana")
    incident(session(False), "chat")
    incident(session(False), "monitor")                                # doesn't say who ran it
    incident(session(False), "grafana", org="o2")
    cur.execute(BACKFILL_SQL)
    cur.execute("SELECT id, started_by_aurora FROM chat_sessions")
    assert dict(cur.fetchall()) == expected
