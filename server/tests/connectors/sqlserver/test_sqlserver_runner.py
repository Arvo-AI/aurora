"""Running an approved query: who may, what runs, and what the log records."""

import json

import pytest

from connectors.sqlserver_connector import client, databases, queries, runner

PROD = {
    "account_id": "db.internal:1433/orders", "name": "orders-prod", "host": "db.internal", "port": 1433,
    "database": "orders", "username": "reader", "password": "secret", "trust_server_certificate": False,
    "timeout_seconds": 30, "row_limit": 500,
}
STAGING = {**PROD, "account_id": "stg.internal:1433/orders", "name": "orders-staging", "host": "stg.internal"}
BLOCKING = {"id": 1, "name": "blocking-sessions", "description": "Who blocks whom", "params": ["min_wait_ms"],
            "sql": "SELECT session_id FROM sys.dm_exec_requests WHERE wait_time > @min_wait_ms", "databases": []}


@pytest.fixture
def world(monkeypatch):
    state = {"records": [PROD], "granted": {PROD["account_id"]}, "queries": [BLOCKING],
             "audit": [], "runs": [], "result": None, "error": None, "write_right": None}

    monkeypatch.setattr(databases, "list_databases", lambda user_id: state["records"])
    monkeypatch.setattr(databases, "allowed", lambda user_id, account_id="": account_id in state["granted"])
    monkeypatch.setattr(databases, "denial", lambda user_id: "Your team was not granted SQL Server.")
    monkeypatch.setattr(queries, "list_queries", lambda user_id: state["queries"])
    monkeypatch.setattr(
        queries, "get_query",
        lambda user_id, name: next((q for q in state["queries"] if q["name"].lower() == name.lower()), None),
    )
    monkeypatch.setattr(runner, "_audit", lambda user_id, record, detail: state["audit"].append((record, detail)))

    class Conn:
        def close(self):
            pass

    def fake_connect(target, timeout):
        state["runs"].append({"target": target, "timeout": timeout})
        return Conn()

    def fake_run(conn, sql, params, row_limit):
        state["runs"][-1].update(sql=sql, params=params, row_limit=row_limit)
        if state["error"]:
            raise state["error"]
        return state["result"] or {"columns": ["session_id"], "rows": [[53]], "row_count": 1, "truncated": False}

    monkeypatch.setattr(client, "write_right", lambda conn: state["write_right"])
    monkeypatch.setattr(client, "connect", fake_connect)
    monkeypatch.setattr(client, "run", fake_run)
    return state


def test_an_approved_query_runs_with_the_databases_limits_and_is_logged(world):
    body = runner.run_approved_query("u1", "Blocking-Sessions", params={"@MIN_WAIT_MS": 500}, session_id="s1")
    assert body["rows"] == [[53]]
    run = world["runs"][0]
    assert run["timeout"] == 30
    assert run["row_limit"] == 500
    # Matched ignoring case and the @, and passed as text under the declared name.
    assert run["params"] == {"min_wait_ms": "500"}
    record, detail = world["audit"][0]
    assert record is PROD
    assert detail["outcome"] == "ok"
    assert detail["sql"] == BLOCKING["sql"]
    assert detail["database"] == "orders-prod"
    assert detail["rows"] == 1
    assert "duration_ms" in detail
    assert detail["session_id"] == "s1"


def test_a_query_that_is_not_approved_never_reaches_sql_server(world):
    body = runner.run_approved_query("u1", "SELECT * FROM users", params={})
    assert body["code"] == "NOT_APPROVED"
    assert "blocking-sessions" in body["error"]
    assert world["runs"] == []
    assert world["audit"][0][1]["outcome"] == "refused"


def test_someone_outside_the_team_is_refused_before_the_query_is_looked_up(world, monkeypatch):
    world["granted"] = set()
    looked_up = []
    monkeypatch.setattr(queries, "get_query", lambda user_id, name: looked_up.append(name))
    body = runner.run_approved_query("outsider", "blocking-sessions", params={"min_wait_ms": "1"})
    assert body["code"] == "CONNECTOR_DENIED"
    assert looked_up == []
    assert world["runs"] == []
    assert world["audit"][0][1]["outcome"] == "refused"


def test_a_database_granted_to_another_team_is_refused_by_name(world):
    world["records"] = [PROD, STAGING]
    world["granted"] = {STAGING["account_id"]}
    body = runner.run_approved_query("u1", "blocking-sessions", database="orders-prod", params={"min_wait_ms": "1"})
    assert body["code"] == "CONNECTOR_DENIED"
    assert world["runs"] == []


def test_with_several_databases_the_caller_must_pick_one(world):
    world["records"] = [PROD, STAGING]
    world["granted"] = {PROD["account_id"], STAGING["account_id"]}
    body = runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "1"})
    assert body["code"] == "DATABASE_REQUIRED"
    assert "orders-prod" in body["error"]
    assert "orders-staging" in body["error"]
    body = runner.run_approved_query("u1", "blocking-sessions", database="ORDERS-STAGING", params={"min_wait_ms": "1"})
    assert body["rows"] == [[53]]
    assert world["runs"][0]["target"].host == "stg.internal"


@pytest.mark.parametrize("params, fragment", [
    ({}, "Missing parameter min_wait_ms"),
    ({"min_wait_ms": "1", "extra": "2"}, "Unknown parameter extra"),
    ({"min_wait_ms": None}, "has no value"),
    ({"min_wait_ms": "x" * 4001}, "longer than"),
])
def test_parameters_must_match_the_declared_ones(world, params, fragment):
    body = runner.run_approved_query("u1", "blocking-sessions", params=params)
    assert body["code"] == "BAD_PARAMS"
    assert fragment in body["error"]
    assert world["runs"] == []
    assert world["audit"][0][1]["outcome"] == "refused"


def test_a_timeout_is_logged_and_names_the_limit(world):
    world["error"] = client.SQLServerError("timeout", "The query was stopped at the timeout")
    body = runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "1"})
    assert body["code"] == "TIMEOUT"
    assert "30s" in body["error"]
    detail = world["audit"][0][1]
    assert detail["outcome"] == "timeout"
    assert "duration_ms" in detail


def test_an_unexpected_failure_is_still_logged_and_says_nothing_of_its_cause(world):
    world["error"] = RuntimeError("driver detail with secret")
    body = runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "1"})
    assert body["code"] == "ERROR"
    assert "secret" not in body["error"]
    detail = world["audit"][0][1]
    assert detail["outcome"] == "error"
    assert "secret" not in detail["error"]


def test_a_value_is_measured_as_sql_server_measures_it(world):
    # 2,001 emoji are 4,002 UTF-16 code units: past nvarchar(4000).
    body = runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "\U0001F600" * 2001})
    assert body["code"] == "BAD_PARAMS"
    assert world["runs"] == []


def test_a_lone_surrogate_is_measured_without_raising(world):
    body = runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "\ud800"})
    assert body["rows"] == [[53]]
    assert world["runs"][0]["params"]["min_wait_ms"] == "\ud800"


def test_the_log_gets_text_postgres_can_store():
    stored = runner._storable({"query": "q\x00", "params": {"\ud800": ["a\udfff"]}, "row_count": 3})
    assert stored == {"query": "q\\x00", "params": {"\\ud800": ["a\\udfff"]}, "row_count": 3}
    json.dumps(stored).encode("utf-8")


def test_a_failed_lookup_of_the_approved_queries_is_logged(world, monkeypatch):
    def broken(user_id, name):
        raise RuntimeError("database down")

    monkeypatch.setattr(queries, "get_query", broken)
    body = runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "1"})
    assert body["code"] == "ERROR"
    assert world["audit"][0][1]["outcome"] == "error"
    assert world["runs"] == []


def test_a_cut_result_carries_a_note_and_the_log_says_so(world):
    world["result"] = {"columns": ["id"], "rows": [[1]] * 500, "row_count": 500, "truncated": True}
    body = runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "1"})
    assert "first 500 rows" in body["note"]
    assert world["audit"][0][1]["truncated"] is True


def test_the_catalog_lists_only_databases_the_caller_may_use(world):
    world["records"] = [PROD, STAGING]
    listing = runner.catalog("u1")
    assert [d["database"] for d in listing["databases"]] == ["orders-prod"]
    assert listing["queries"][0]["params"] == ["min_wait_ms"]
    world["granted"] = set()
    assert runner.catalog("u1")["code"] == "NOT_CONNECTED"


def test_a_login_that_can_write_is_not_used(world):
    world["write_right"] = "EXECUTE on [dbo].[close_order]"
    body = runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "1"})
    assert body["code"] == "LOGIN_CAN_WRITE"
    assert "sql" not in world["runs"][0]
    assert world["audit"][0][1]["outcome"] == "refused"
    assert "close_order" in body["error"]


ORDERS_ONLY = {**BLOCKING, "id": 2, "name": "open-orders", "params": [], "databases": [PROD["account_id"]]}


def test_a_query_limited_to_other_databases_is_refused_and_not_run(world):
    world["records"] = [PROD, STAGING]
    world["granted"] = {PROD["account_id"], STAGING["account_id"]}
    world["queries"] = [BLOCKING, ORDERS_ONLY]
    body = runner.run_approved_query("u1", "open-orders", "orders-staging")
    assert body["code"] == "NOT_APPROVED"
    assert "not approved for orders-staging" in body["error"]
    # What is approved there is listed, and the query limited elsewhere is not.
    assert body["error"].endswith("Approved for orders-staging: blocking-sessions")
    assert world["runs"] == []
    assert runner.run_approved_query("u1", "open-orders", "orders-prod")["rows"] == [[53]]


def test_the_catalog_leaves_out_queries_for_databases_the_caller_cannot_use(world):
    world["records"] = [PROD, STAGING]
    world["granted"] = {STAGING["account_id"]}
    world["queries"] = [BLOCKING, ORDERS_ONLY]
    assert [q["name"] for q in runner.catalog("u1")["queries"]] == ["blocking-sessions"]
    world["granted"] = {PROD["account_id"], STAGING["account_id"]}
    listed = {q["name"]: q for q in runner.catalog("u1")["queries"]}
    assert listed["open-orders"]["only_on"] == ["orders-prod"]
    assert "only_on" not in listed["blocking-sessions"]


def test_a_slack_guest_is_named_in_the_log(world, monkeypatch):
    from utils.auth import connector_access

    monkeypatch.setattr(connector_access, "pinned_roles", lambda: ["viewer"])
    monkeypatch.setattr(runner, "_slack_sender", lambda user_id, session_id: "U0GUEST")
    runner.run_approved_query("owner", "blocking-sessions", params={"min_wait_ms": "1"}, session_id="s1")
    detail = world["audit"][0][1]
    assert detail["slack_guest"] is True
    assert detail["slack_user"] == "U0GUEST"


def test_a_member_is_not_marked_as_a_guest(world):
    runner.run_approved_query("u1", "blocking-sessions", params={"min_wait_ms": "1"}, session_id="s1")
    assert "slack_guest" not in world["audit"][0][1]
