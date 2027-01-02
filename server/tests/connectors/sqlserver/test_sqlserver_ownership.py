"""The database list belongs to the org: one secret whoever saves it, kept when the
member who saved it leaves, and a removal does not reach a newer registration."""

import pytest
from flask import Flask

from connectors.sqlserver_connector import client, databases
from routes import org_routes
from routes.sqlserver import sqlserver_routes

RECORD = {"host": "db.internal", "port": 1433, "database": "orders", "username": "reader", "password": "p"}


def test_the_list_is_stored_under_the_org_whoever_saves_it(monkeypatch):
    from utils.auth import token_management
    from utils.db import org_scope

    stored = []
    monkeypatch.setattr(org_scope, "resolve_org", lambda user_id: "org-1")
    monkeypatch.setattr(token_management, "store_tokens_in_db", lambda *a, **k: stored.append(k))
    monkeypatch.setattr(databases, "sync_connections", lambda *a: None)
    databases.store_databases("admin-a", [RECORD])
    databases.store_databases("admin-b", [RECORD])
    assert {k["secret_name"] for k in stored} == {"aurora-dev-org-org-1-sqlserver-token"}
    assert {k["org_id"] for k in stored} == {"org-1"}


def test_without_an_org_nothing_is_stored(monkeypatch):
    from utils.db import org_scope

    monkeypatch.setattr(org_scope, "resolve_org", lambda user_id: None)
    with pytest.raises(RuntimeError):
        databases.store_databases("u1", [RECORD])


class Cursor:
    def __init__(self, member):
        self.member = member
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return (self.member,) if self.member else None

    def fetchall(self):
        return []


def test_a_leaver_hands_the_list_to_a_member_who_stays():
    cursor = Cursor("admin-b")
    org_routes._hand_over_org_owned(cursor, "admin-a", "org-1")
    updates = [(sql, params) for sql, params in cursor.executed if sql.startswith('UPDATE "')]
    assert [sql.split('"')[1] for sql, _ in updates] == ["user_tokens", "user_connections"]
    assert all(params == ("admin-b", "admin-a", "org-1", list(org_routes._ORG_OWNED_PROVIDERS)) for _, params in updates)


def test_with_nobody_left_the_list_goes_with_the_org():
    cursor = Cursor(None)
    org_routes._hand_over_org_owned(cursor, "admin-a", "org-1")
    assert not [sql for sql, _ in cursor.executed if sql.startswith("UPDATE")]


@pytest.fixture
def app():
    return Flask(__name__)


def test_a_removal_does_not_reach_a_newer_registration(app, monkeypatch):
    monkeypatch.setattr(databases, "allowed", lambda *a: True)
    records = [{**RECORD, "account_id": "db.internal:1433/orders", "validated_at": "2026-12-21T22:00:00+00:00"}]
    with app.app_context():
        removed, failure = sqlserver_routes._removal("u1", records, "db.internal:1433/orders", "2026-12-21T21:00:00+00:00")
        assert removed is None
        assert failure[1] == 409
        removed, failure = sqlserver_routes._removal("u1", records, "db.internal:1433/orders", "2026-12-21T22:00:00+00:00")
    assert removed == {"db.internal:1433/orders"}
    assert failure is None


def test_a_login_that_can_write_is_not_registered_and_the_right_is_named(app, monkeypatch):
    monkeypatch.setattr(
        client, "probe", lambda target: {"version": "16", "edition": "Developer", "write_right": "UPDATE on [dbo].[notes]"},
    )
    incoming = {**RECORD, "name": None, "trust_server_certificate": False, "timeout_seconds": 30, "row_limit": 500}
    with app.app_context():
        facts, failure = sqlserver_routes._checked_login("u1", incoming, "db.internal:1433/orders")
    assert facts is None
    assert failure[1] == 400
    message = failure[0].get_json()["error"]
    assert "UPDATE on [dbo].[notes]" in message
    assert "can only read" in message


INCOMING = {**RECORD, "name": None, "trust_server_certificate": False, "timeout_seconds": 30, "row_limit": 500}
CHECKED = {**INCOMING, "account_id": "db.internal:1433/orders", "validated_at": "2026-12-21T21:00:00+00:00"}


def test_a_change_made_while_the_login_was_checked_is_not_overwritten(app, monkeypatch):
    newer = {**CHECKED, "username": "other", "validated_at": "2026-12-21T21:00:05+00:00"}
    monkeypatch.setattr(sqlserver_routes, "_load_for_change", lambda user_id: ([newer], None))
    monkeypatch.setattr(databases, "allowed", lambda *a: True)
    monkeypatch.setattr(databases, "store_databases", lambda *a: pytest.fail("stored"))
    with app.app_context():
        failure, record = sqlserver_routes._store_database("u1", dict(INCOMING), CHECKED["account_id"], CHECKED, {})
    assert record is None
    assert failure[1] == 409


def test_a_database_added_while_another_was_checked_is_not_overwritten(app, monkeypatch):
    monkeypatch.setattr(sqlserver_routes, "_load_for_change", lambda user_id: ([CHECKED], None))
    monkeypatch.setattr(databases, "store_databases", lambda *a: pytest.fail("stored"))
    with app.app_context():
        failure, _record = sqlserver_routes._store_database("u1", dict(INCOMING), CHECKED["account_id"], None, {})
    assert failure[1] == 409


def test_an_unchanged_registration_is_stored_with_what_the_check_found(app, monkeypatch):
    stored = []
    monkeypatch.setattr(sqlserver_routes, "_load_for_change", lambda user_id: ([CHECKED], None))
    monkeypatch.setattr(databases, "allowed", lambda *a: True)
    monkeypatch.setattr(databases, "store_databases", lambda user_id, records: stored.append(records))
    with app.app_context():
        failure, record = sqlserver_routes._store_database(
            "u1", {**INCOMING, "row_limit": 100}, CHECKED["account_id"], CHECKED, {"version": "16", "edition": "Dev"},
        )
    assert failure is None
    assert stored[0] == [record]
    assert record["row_limit"] == 100
    assert record["version"] == "16"
    assert "write_right" not in record


def test_setup_org_hands_the_list_over_before_the_member_moves():
    """Creating an org moves the member's data without _transfer_user_to_org.
    Read from the source: importing the auth routes needs Redis."""
    from pathlib import Path

    source = (Path(__file__).parents[3] / "routes" / "auth_routes.py").read_text()
    source = source[source.index("def setup_org("):]
    assert source.index("_hand_over_org_owned(cursor, user_id, existing_org_id)") < source.index(
        "migrate_user_to_org(cursor, user_id, org_id)"
    )
