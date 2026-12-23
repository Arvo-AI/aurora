"""Each database is its own scope on the Access tab, and a query can be limited to some."""

import pytest
from flask import Flask

from connectors.sqlserver_connector import databases, queries
from routes import connector_access
from routes.sqlserver import sqlserver_routes

PROD = {"account_id": "prod.internal:1433/orders", "name": "orders-prod", "host": "prod.internal", "database": "orders"}
BILLING = {"account_id": "bill.internal:1433/billing", "name": None, "host": "bill.internal", "database": "billing"}


def test_the_only_database_is_still_its_own_scope_and_shows_its_name(monkeypatch):
    # An empty scope would match every database, including one added later.
    monkeypatch.setattr(databases, "list_databases", lambda user_id: [PROD])
    scopes = connector_access._sqlserver_scopes("u1")
    assert [(s["id"], s["label"]) for s in scopes] == [("prod.internal:1433/orders", "orders-prod")]


def test_every_database_is_listed_by_the_name_people_know_it_by(monkeypatch):
    monkeypatch.setattr(databases, "list_databases", lambda user_id: [PROD, BILLING])
    assert [s["label"] for s in connector_access._sqlserver_scopes("u1")] == ["orders-prod", "billing on bill.internal"]


@pytest.fixture
def granted(monkeypatch):
    monkeypatch.setattr(databases, "list_databases", lambda user_id: [PROD, BILLING])
    monkeypatch.setattr(databases, "allowed", lambda user_id, account_id="": account_id == PROD["account_id"])


def test_a_database_the_caller_was_not_granted_is_counted_not_named(granted):
    query = {"id": 1, "name": "q", "databases": [PROD["account_id"], BILLING["account_id"]]}
    shown = sqlserver_routes._shown(query, sqlserver_routes._granted_ids("u1"))
    assert shown["databases"] == [PROD["account_id"]]
    assert shown["otherDatabases"] == 1


def test_a_query_can_only_be_limited_to_granted_databases(granted):
    fields = {"databases": [BILLING["account_id"]]}
    assert "granted" in sqlserver_routes._limit_problem("u1", "org-1", None, fields)


def test_a_change_keeps_the_databases_the_caller_cannot_see(granted, monkeypatch):
    stored = {"id": 7, "databases": [PROD["account_id"], BILLING["account_id"]]}
    monkeypatch.setattr(queries, "list_queries", lambda user_id, org_id=None: [stored])
    fields = {"databases": [PROD["account_id"]]}
    assert sqlserver_routes._limit_problem("u1", "org-1", 7, fields) is None
    assert fields["databases"] == [PROD["account_id"], BILLING["account_id"]]
    # Clearing the ones they can see does not open the query to every database.
    fields = {"databases": []}
    sqlserver_routes._limit_problem("u1", "org-1", 7, fields)
    assert fields["databases"] == [BILLING["account_id"]]


def test_the_compile_check_uses_only_the_databases_the_query_may_run_on(granted, monkeypatch):
    from connectors.sqlserver_connector import client

    monkeypatch.setattr(databases, "allowed", lambda user_id, account_id="": True)
    checked = []
    monkeypatch.setattr(client.Target, "from_record", classmethod(lambda cls, record: record))
    monkeypatch.setattr(client, "compile_error", lambda target, sql, params: checked.append(target["account_id"]))
    problem = sqlserver_routes._compile_problem("u1", {"sql": "SELECT 1", "params": [], "databases": [BILLING["account_id"]]})
    assert problem is None
    assert checked == [BILLING["account_id"]]


def test_the_query_log_says_when_a_slack_guest_asked():
    assert sqlserver_routes._who("owner@example.com", {}) == "owner@example.com"
    assert sqlserver_routes._who("owner@example.com", {"slack_guest": True, "slack_user": "U0GUEST"}) == (
        "Slack user U0GUEST with no Aurora account, through owner@example.com"
    )


def test_adding_a_database_is_logged_without_the_password(monkeypatch):
    events = []
    monkeypatch.setattr(sqlserver_routes, "record_audit_event", lambda *a: events.append(a))
    monkeypatch.setattr(sqlserver_routes, "get_org_id_from_request", lambda: "org-1")
    record = {**PROD, "port": 1433, "username": "reader", "password": "secret", "trust_server_certificate": False,
              "timeout_seconds": 30, "row_limit": 500}
    with Flask(__name__).test_request_context():
        sqlserver_routes._audit_database("u1", "sql_database_added", record)
    org, user, action, resource, resource_id, detail, _request = events[0]
    assert (org, action, resource_id) == ("org-1", "sql_database_added", PROD["account_id"])
    assert detail["login"] == "reader"
    assert detail["host"] == "prod.internal"
    assert "secret" not in repr(detail)
