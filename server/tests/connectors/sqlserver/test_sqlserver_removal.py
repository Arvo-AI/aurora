"""Saving a database through the route, and what removing one takes with it:
its Access rules and its place in approved queries, committed only once the list is saved."""

import contextlib

import pytest
from flask import Flask

from connectors.sqlserver_connector import client, databases, queries
from routes import user_connections
from routes.sqlserver import sqlserver_routes
from utils.auth import connector_access, rbac_decorators

ORDERS = "db.internal:1433/orders"
BILLING = "db.internal:1433/billing"
RECORD = {"host": "db.internal", "port": 1433, "database": "orders", "username": "reader", "password": "p"}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(rbac_decorators, "get_user_id_from_request", lambda: "u1")
    monkeypatch.setattr(rbac_decorators, "get_org_id_from_request", lambda: "o1")
    monkeypatch.setattr(rbac_decorators, "enforce_with_reload", lambda *a: True)
    monkeypatch.setattr(sqlserver_routes, "get_org_id_from_request", lambda: "o1")
    monkeypatch.setattr(sqlserver_routes, "clear_credentials_cache", lambda user_id: None)
    monkeypatch.setattr(databases, "databases_lock", lambda user_id: contextlib.nullcontext())
    monkeypatch.setattr(databases, "allowed", lambda *a: True)
    audits = []
    monkeypatch.setattr(sqlserver_routes, "record_audit_event", lambda *a: audits.append(a))
    flask_app = Flask(__name__)
    flask_app.register_blueprint(sqlserver_routes.sqlserver_bp, url_prefix="/sqlserver")
    flask_app.audits = audits
    return flask_app


def test_adding_a_database_through_the_route_saves_and_logs_it(app, monkeypatch):
    stored = []
    monkeypatch.setattr(sqlserver_routes, "_load_for_change", lambda user_id: (stored[-1] if stored else [], None))
    monkeypatch.setattr(client, "probe", lambda target: {"version": "16", "edition": "Dev", "write_right": None})
    monkeypatch.setattr(databases, "store_databases", lambda user_id, records: stored.append(records))
    monkeypatch.setattr(databases, "list_databases", lambda user_id, **k: stored[-1])
    response = app.test_client().post("/sqlserver/connect", json=RECORD)
    assert response.status_code == 200, response.get_json()
    assert stored[-1][0]["account_id"] == ORDERS
    action, resource_id, detail = app.audits[0][2], app.audits[0][4], app.audits[0][5]
    assert (action, resource_id) == ("sql_database_added", ORDERS)
    assert "p" not in detail.values()


class FakeConn:
    def __init__(self):
        self.committed = False

    def cursor(self):
        return contextlib.nullcontext(object())

    def commit(self):
        self.committed = True


@pytest.fixture
def removal(app, monkeypatch):
    conn = FakeConn()
    monkeypatch.setattr(sqlserver_routes.db_pool, "get_connection", lambda: contextlib.nullcontext(conn))
    monkeypatch.setattr(sqlserver_routes, "set_rls_context", lambda *a, **k: "o1")
    records = [
        {**RECORD, "account_id": ORDERS, "validated_at": "t1"},
        {**RECORD, "database": "billing", "account_id": BILLING, "validated_at": "t2"},
    ]
    monkeypatch.setattr(sqlserver_routes, "_load_for_change", lambda user_id: (records, None))
    forgotten = []

    def forget_databases(cur, org_id, removed):
        forgotten.append(("queries", set(removed)))
        return [(True, {"id": 7, "name": "q", "sql": "s", "params": [], "databases": []})]

    def forget_scopes(cur, org_id, connector, removed, user_id):
        forgotten.append(("rules", set(removed)))

    monkeypatch.setattr(queries, "forget_databases", forget_databases)
    monkeypatch.setattr(sqlserver_routes, "forget_scopes", forget_scopes)
    app.conn, app.forgotten = conn, forgotten
    return app


def test_removing_a_database_forgets_its_rules_and_queries(removal, monkeypatch):
    monkeypatch.setattr(databases, "store_databases", lambda user_id, records: None)
    response = removal.test_client().delete(f"/sqlserver/disconnect?account={ORDERS}")
    assert response.status_code == 200, response.get_json()
    assert removal.forgotten == [("queries", {ORDERS}), ("rules", {ORDERS})]
    assert removal.conn.committed
    assert [a[2] for a in removal.audits] == ["sql_database_removed", "sql_query_deleted"]


def test_nothing_is_forgotten_when_the_list_is_not_saved(removal, monkeypatch):
    def fail(*_a):
        raise RuntimeError("vault down")

    monkeypatch.setattr(databases, "store_databases", fail)
    response = removal.test_client().delete(f"/sqlserver/disconnect?account={ORDERS}")
    assert response.status_code == 500
    assert not removal.conn.committed
    assert removal.audits == []


class Cursor:
    """Answers the statements the cleanup helpers send, from rows given up front."""

    def __init__(self, results):
        self.results = list(results)
        self.sent = []

    def execute(self, sql, params=None):
        self.sent.append((" ".join(sql.split()), params))

    def fetchall(self):
        return self.results.pop(0)

    def fetchone(self):
        return self.results.pop(0)


def _query_row(query_id, limited_to):
    return (query_id, f"q{query_id}", "", "SELECT 1", "[]", "u1", None, limited_to)


def test_a_query_keeps_its_other_databases_and_one_left_with_none_is_deleted():
    cur = Cursor([[_query_row(1, [ORDERS, BILLING]), _query_row(2, [ORDERS])]])
    changed = queries.forget_databases(cur, "o1", {ORDERS})
    assert [(deleted, q["id"], q["databases"]) for deleted, q in changed] == [(False, 1, [BILLING]), (True, 2, [])]
    assert cur.sent[1][0].startswith("UPDATE sqlserver_queries SET databases")
    assert cur.sent[1][1][0] == f'["{BILLING}"]'
    assert cur.sent[2][0].startswith("DELETE FROM sqlserver_queries")


def test_a_team_whose_last_rule_goes_stays_limited():
    # Team t1 had rules only for orders; the everyone audience still has billing's.
    cur = Cursor([[("t1",), ("",)], (1,), None])
    connector_access.forget_scopes(cur, "o1", "sqlserver", {ORDERS}, "u1")
    inserts = [params for sql, params in cur.sent if sql.startswith("INSERT")]
    assert inserts == [("o1", "t1", "sqlserver", connector_access.RESTRICTED_MARKER, "u1")]


def test_the_connections_list_names_only_granted_databases(monkeypatch):
    rows = [
        {"provider": "aws", "account_id": "123"},
        {"provider": "sqlserver", "account_id": ORDERS},
        {"provider": "sqlserver", "account_id": BILLING},
    ]
    monkeypatch.setattr(user_connections, "list_active_connections", lambda user_id: rows)
    monkeypatch.setattr(databases, "allowed", lambda user_id, account_id: account_id == BILLING)
    assert [r["account_id"] for r in user_connections.get_user_connections_from_db("u1")] == ["123", BILLING]
