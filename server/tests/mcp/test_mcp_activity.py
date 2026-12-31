"""Every MCP tool call and resource read is recorded with its outcome, and recording never fails a call."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from aurora_mcp import activity
from aurora_mcp.dispatch import _do_call_tool
from aurora_mcp.activity import ERROR, OK, REFUSED, identify, run_recorded, tool_label, write_call

from types import SimpleNamespace

from aurora_mcp.tools_gated import _SPEC_BY_NAME, _not_connected_error

from .conftest import make_captured_api_call


def _run(call, name="list_incidents", arguments=None):
    recorded = []

    def record(tool, outcome, ms):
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

    def record(tool, outcome, ms):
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
    assert [(t, o) for t, o, _ in recorded] == [("call_tool:(unknown tool)", REFUSED)]


@pytest.mark.parametrize("returned", [
    {"error": "jql_required"},
    ([], {"error": "jql_required"}),
    ([], {"result": {"error": "jql_required"}}),
    [SimpleNamespace(type="text", text='{"error": "jql_required"}')],  # FastMCP's TextContent
    [SimpleNamespace(content='{"error": "status 500"}', mime_type="application/json")],  # a resource read
])
def test_a_returned_error_is_recorded_as_an_error(returned):
    async def call(name, arguments):
        return returned

    result, recorded = _run(call, "query_jira")

    assert result is returned
    assert [o for _, o, _ in recorded] == [ERROR]


def test_a_resource_read_that_returns_data_is_ok():
    async def call(name, arguments):
        return [SimpleNamespace(content='{"incidents": []}', mime_type="application/json")]

    assert _run(call, "resource:aurora://incidents/recent")[1][0][:2] == ("resource:aurora://incidents/recent", OK)


def test_a_result_that_mentions_an_error_further_down_is_ok():
    async def call(name, arguments):
        return {"sources": [{"source": "memory", "error": "search_failed"}]}

    assert [o for _, o, _ in _run(call)[1]] == [OK]


def test_an_integration_that_is_not_connected_is_recorded_as_refused():
    async def call(name, arguments):
        return _not_connected_error(_SPEC_BY_NAME["query_jira"])

    assert [o for _, o, _ in _run(call, "query_jira")[1]] == [REFUSED]


def test_a_recording_failure_does_not_fail_the_call():
    async def call(name, arguments):
        return "done"

    def record(tool, outcome, ms):
        raise RuntimeError("database down")

    assert asyncio.run(run_recorded(call, "list_incidents", {}, record)) == "done"


def test_refusal_outside_a_call_is_ignored():
    activity.mark_refused()  # no call in progress: nothing to mark, no error


@pytest.mark.parametrize("name, arguments, label", [
    ("list_incidents", {"limit": 5}, "list_incidents"),
    ("call_tool", {"name": "datadog_logs_search", "args": {}}, "call_tool:datadog_logs_search"),
    ("call_tool", {"args": {}}, "call_tool"),
    ("call_tool", {"name": "terraform_apply"}, "call_tool:(unknown tool)"),
    ("call_tool", {"name": "sk_live_51Hx"}, "call_tool:(unknown tool)"),
    ("call_tool", {"name": 7}, "call_tool:(unknown tool)"),
    ("call_tool", {"name": "drop\u0000table"}, "call_tool:(unknown tool)"),
])
def test_tool_label_names_what_ran_and_nothing_else(name, arguments, label):
    assert tool_label(name, arguments) == label


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _limiter(clock):
    return activity.CallLimiter(windows=((60, 3), (86400, 5)), clock=clock)


def test_a_token_is_stopped_at_its_per_minute_limit_and_told_when_to_retry():
    clock = _Clock()
    limiter = _limiter(clock)
    for _ in range(3):
        limiter.check(1)

    with pytest.raises(activity.RateLimited, match="3 calls in the last minute. Try again in 60 seconds"):
        limiter.check(1)
    limiter.check(2)  # another token has its own count

    clock.now += 60
    limiter.check(1)


def test_a_token_is_stopped_at_its_daily_limit_across_minutes():
    clock = _Clock()
    limiter = _limiter(clock)
    for _ in range(5):
        limiter.check(1)
        clock.now += 30

    with pytest.raises(activity.RateLimited, match="5 calls in the last day"):
        limiter.check(1)
    clock.now += 86400
    limiter.check(1)


def test_when_the_minute_and_the_day_are_both_full_the_longer_wait_is_given():
    clock = _Clock()
    limiter = _limiter(clock)
    for _ in range(2):
        limiter.check(1)
    clock.now += 60
    for _ in range(3):  # this minute is full, and so is the day
        limiter.check(1)

    with pytest.raises(activity.RateLimited, match="5 calls in the last day. Try again in 86340 seconds"):
        limiter.check(1)


def test_a_refused_call_does_not_count():
    clock = _Clock()
    limiter = _limiter(clock)
    for _ in range(3):
        limiter.check(1)
    for _ in range(10):
        with pytest.raises(activity.RateLimited):
            limiter.check(1)

    clock.now += 60
    for _ in range(2):  # the day has 2 calls left, not fewer
        limiter.check(1)
    with pytest.raises(activity.RateLimited, match="last day"):
        limiter.check(1)


# ---------------------------------------------------------------------------
# The row itself (Postgres; skipped when it is not reachable)
# ---------------------------------------------------------------------------

@pytest.fixture
def db(db_session):
    with db_session.cursor() as cur:
        cur.execute("""
            CREATE TEMP TABLE mcp_tokens (
                id SERIAL PRIMARY KEY, token VARCHAR(128) UNIQUE NOT NULL,
                user_id TEXT NOT NULL, org_id VARCHAR(255),
                status TEXT DEFAULT 'active', expires_at TIMESTAMP, issued_by TEXT
            );
            CREATE TEMP TABLE mcp_token_calls (
                id BIGSERIAL PRIMARY KEY,
                token_id INTEGER NOT NULL REFERENCES mcp_tokens(id) ON DELETE CASCADE,
                org_id VARCHAR(255) NOT NULL, user_id TEXT NOT NULL, tool TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK (outcome IN ('ok', 'error', 'refused')),
                duration_ms INTEGER, called_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TEMP TABLE users (id TEXT PRIMARY KEY, org_id VARCHAR(255), role TEXT);
            INSERT INTO users VALUES ('u-1', 'org-1', 'editor'), ('u-2', 'org-2', 'editor'),
                ('u-ex-admin', 'org-1', 'editor');
            INSERT INTO mcp_tokens (token, user_id, org_id) VALUES
                ('sha256:a', 'u-1', 'org-1'), ('sha256:b', 'u-2', 'org-2'),
                ('sha256:gone', 'u-gone', 'org-1');
            INSERT INTO mcp_tokens (token, user_id, org_id, status, expires_at) VALUES
                ('sha256:revoked', 'u-1', 'org-1', 'revoked', NULL),
                ('sha256:expired', 'u-1', 'org-1', 'active', NOW() - INTERVAL '1 day');
            -- Issued to u-1 by an admin who is one no longer: paused.
            INSERT INTO mcp_tokens (token, user_id, org_id, issued_by) VALUES
                ('sha256:paused', 'u-1', 'org-1', 'u-ex-admin');
        """)
    db_session.commit()
    return db_session


def _rows(db):
    with db.cursor() as cur:
        cur.execute("SELECT token_id, org_id, user_id, tool, outcome, duration_ms FROM mcp_token_calls ORDER BY id")
        return cur.fetchall()


def test_a_live_token_is_identified_with_its_org_and_owner(db):
    assert identify(db, "sha256:a") == (1, "org-1", "u-1")


@pytest.mark.parametrize("digest", ["sha256:nope", "sha256:revoked", "sha256:expired", "sha256:gone", "sha256:paused"])
def test_an_unknown_or_dead_token_is_not_identified(db, digest):
    assert identify(db, digest) is None


def test_a_call_is_stored_against_its_token_and_org(db):
    write_call(db, (1, "org-1", "u-1"), "list_incidents", OK, 42)

    assert _rows(db) == [(1, "org-1", "u-1", "list_incidents", OK, 42)]


def test_a_call_keeps_the_time_it_ended_not_the_time_it_was_written(db):
    ended = datetime.now(timezone.utc) - timedelta(minutes=5)

    write_call(db, (1, "org-1", "u-1"), "list_incidents", OK, 3, ended)

    with db.cursor() as cur:
        cur.execute("SELECT called_at FROM mcp_token_calls")
        assert cur.fetchone()[0] == ended


def test_a_call_is_stored_even_if_its_token_was_revoked_while_it_ran(db):
    caller = identify(db, "sha256:a")
    with db.cursor() as cur:
        cur.execute("UPDATE mcp_tokens SET status = 'revoked' WHERE token = 'sha256:a'")
    db.commit()

    write_call(db, caller, "trigger_rca", OK, 900)

    assert [r[3] for r in _rows(db)] == ["trigger_rca"]


def test_an_operation_is_recorded_by_its_route_and_never_by_what_was_typed():
    from types import SimpleNamespace

    from aurora_mcp.activity import REFUSED, note_operation, run_recorded

    rows = []

    async def call(_name, _args):
        note_operation(SimpleNamespace(status_code=403, headers={"X-Aurora-Operation": "DELETE /api/actions/<action_id>"}))
        return {"error": "Forbidden"}

    asyncio.run(run_recorded(call, "call_tool", {"name": "DELETE /api/actions/secret-id"}, lambda *row: rows.append(row)))
    assert rows[0][:2] == ("DELETE /api/actions/<action_id>", REFUSED)
