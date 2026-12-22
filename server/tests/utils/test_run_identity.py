"""Runs nobody asked for are Aurora's; anything a person asked for stays theirs."""

import json
import uuid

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
