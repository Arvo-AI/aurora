"""Every MCP tool call is recorded with its outcome, and recording never fails a call."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from aurora_mcp import activity
from aurora_mcp.dispatch import _do_call_tool
from aurora_mcp.activity import ERROR, OK, REFUSED, run_recorded, tool_label, write_call

from .conftest import make_captured_api_call


def _run(call, name="list_incidents", arguments=None):
    recorded = []

    async def record(tool, outcome, ms):
        recorded.append((tool, outcome, ms))

    async def go():
        return await run_recorded(call, name, arguments or {}, record)

    return asyncio.run(go()), recorded


def test_a_call_that_returns_is_recorded_ok():
    async def call(name, arguments):
        return {"incidents": []}

    result, recorded = _run(call)

    assert result == {"incidents": []}
    assert [(t, o) for t, o, _ in recorded] == [("list_incidents", OK)]
    assert recorded[0][2] >= 0


def test_a_call_that_raises_is_recorded_as_an_error_and_still_raises():
    async def call(name, arguments):
        raise ValueError("Aurora API returned status 500")

    recorded = []

    async def record(tool, outcome, ms):
        recorded.append((tool, outcome))

    with pytest.raises(ValueError):
        asyncio.run(run_recorded(call, "get_incident", {}, record))
    assert recorded == [("get_incident", ERROR)]


def test_a_dispatch_refusal_is_recorded_as_refused():
    api_call, captured = make_captured_api_call()

    async def call(name, arguments):
        return await _do_call_tool(api_call, "u1", arguments["name"], {})

    result, recorded = _run(call, "call_tool", {"name": "terraform_apply"})

    assert result["error"] == "tool_not_allowlisted"
    assert captured == []
    assert [(t, o) for t, o, _ in recorded] == [("call_tool:terraform_apply", REFUSED)]


def test_a_recording_failure_does_not_fail_the_call():
    async def call(name, arguments):
        return "done"

    async def record(tool, outcome, ms):
        raise RuntimeError("database down")

    assert asyncio.run(run_recorded(call, "list_incidents", {}, record)) == "done"


def test_refusal_outside_a_call_is_ignored():
    activity.mark_refused()  # no call in progress: nothing to mark, no error


@pytest.mark.parametrize("name, arguments, label", [
    ("list_incidents", {"limit": 5}, "list_incidents"),
    ("call_tool", {"name": "get_postmortem", "args": {"id": 1}}, "call_tool:get_postmortem"),
    ("call_tool", {"args": {}}, "call_tool"),
    ("call_tool", {"name": 7}, "call_tool"),
    ("call_tool", {"name": "x" * 500}, "call_tool:" + "x" * 100),
])
def test_tool_label_names_what_ran_and_nothing_else(name, arguments, label):
    assert tool_label(name, arguments) == label


# ---------------------------------------------------------------------------
# The row itself (Postgres; skipped when it is not reachable)
# ---------------------------------------------------------------------------

@pytest.fixture
def db(db_session):
    with db_session.cursor() as cur:
        cur.execute("""
            CREATE TEMP TABLE mcp_tokens (
                id SERIAL PRIMARY KEY, token VARCHAR(128) UNIQUE NOT NULL,
                user_id TEXT NOT NULL, org_id VARCHAR(255)
            );
            CREATE TEMP TABLE mcp_token_calls (
                id BIGSERIAL PRIMARY KEY,
                token_id INTEGER NOT NULL REFERENCES mcp_tokens(id) ON DELETE CASCADE,
                org_id VARCHAR(255) NOT NULL, user_id TEXT NOT NULL, tool TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'error', 'refused')),
                duration_ms INTEGER, called_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            INSERT INTO mcp_tokens (token, user_id, org_id) VALUES
                ('sha256:a', 'u-1', 'org-1'), ('sha256:b', 'u-2', 'org-2');
        """)
    db_session.commit()
    activity._last_prune.clear()
    return db_session


def _rows(db):
    with db.cursor() as cur:
        cur.execute("SELECT token_id, org_id, user_id, tool, outcome, duration_ms FROM mcp_token_calls ORDER BY id")
        return cur.fetchall()


def test_a_call_is_stored_against_its_token_and_org(db):
    write_call(db, "sha256:a", "list_incidents", OK, 42)

    assert _rows(db) == [(1, "org-1", "u-1", "list_incidents", OK, 42)]


def test_an_unknown_token_stores_nothing(db):
    write_call(db, "sha256:nope", "list_incidents", OK, 1)

    assert _rows(db) == []


def test_calls_older_than_the_retention_are_pruned_for_that_org_only(db):
    old = datetime.now(timezone.utc) - timedelta(days=activity.RETENTION_DAYS + 1)
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO mcp_token_calls (token_id, org_id, user_id, tool, outcome, called_at) "
            "VALUES (%s, %s, %s, 'old', 'ok', %s)",
            [(1, "org-1", "u-1", old), (2, "org-2", "u-2", old)],
        )
    db.commit()

    write_call(db, "sha256:a", "new", OK, 1)

    assert sorted((r[1], r[3]) for r in _rows(db)) == [("org-1", "new"), ("org-2", "old")]
