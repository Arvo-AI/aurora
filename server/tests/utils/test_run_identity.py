"""Runs nobody asked for are Aurora's; anything a person asked for stays theirs."""

import json
import re
import uuid
from pathlib import Path

import pytest

from utils.run_identity import BACKFILL_SQL, PERSON_SOURCES, started_by_aurora

CASES = [
    # (trigger metadata, the action run's trigger source, started by Aurora)
    ({"source": "change_gating"}, None, True),
    ({"source": "grafana"}, None, True),
    ({"source": "a_future_alert_source"}, None, True),
    ({"source": "team_routing"}, None, True),
    ({"source": "prediscovery", "trigger": "scheduled"}, None, True),
    ({"source": "prediscovery", "trigger": "manual"}, None, False),
    ({"source": "monitor_question", "trigger": "schedule"}, None, True),
    ({"source": "monitor_question", "trigger": "manual"}, None, False),
    ({"source": "action", "trigger": "schedule"}, "schedule", True),
    ({"source": "action", "trigger": "on_incident"}, "on_incident", True),
    ({"source": "action"}, None, False),                       # Run now
    ({"source": "action", "trigger": "manual"}, "postmortem_generation", False),
    ({}, None, False),
    *(({"source": s}, None, False) for s in PERSON_SOURCES),
]


@pytest.mark.parametrize("meta, _run, expected", CASES)
def test_rule(meta, _run, expected):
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
                id text, ui_state jsonb, started_by_aurora boolean NOT NULL DEFAULT false);
            CREATE TEMP TABLE action_runs (chat_session_id text, trigger_context jsonb);
        """)
        yield cursor


def test_backfill_follows_the_same_rule(cur):
    expected = {}
    for meta, run_source, by_aurora in CASES:
        sid = str(uuid.uuid4())
        expected[sid] = by_aurora
        cur.execute("INSERT INTO chat_sessions (id, ui_state) VALUES (%s, %s)",
                    (sid, json.dumps({"isBackground": True, "triggerMetadata": meta})))
        if meta.get("source") == "action":
            cur.execute("INSERT INTO action_runs VALUES (%s, %s)",
                        (sid, json.dumps({"source": run_source} if run_source else {})))
    # A web chat is a person's whatever its metadata says.
    expected["web"] = False
    cur.execute("INSERT INTO chat_sessions (id, ui_state) VALUES ('web', %s)",
                (json.dumps({"triggerMetadata": {"source": "grafana"}}),))
    cur.execute(BACKFILL_SQL)
    cur.execute("SELECT id, started_by_aurora FROM chat_sessions")
    assert dict(cur.fetchall()) == expected
