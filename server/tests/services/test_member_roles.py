"""A role change writes the permission store and the role column together.

Runs the real ``change_member_role`` against Postgres (skipped when it is not
reachable); the permission store is stood in for.
"""

import threading
import time
import uuid
from unittest.mock import MagicMock

import pytest

from services import member_roles
from services.member_roles import LastAdmin, change_member_role
from utils.db.connection_pool import db_pool


@pytest.fixture
def member(aurora_schema, monkeypatch):
    org, user = str(uuid.uuid4()), str(uuid.uuid4())
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, %s, %s)", (org, "roles", org))
        cur.execute(
            """INSERT INTO users (id, email, password_hash, name, org_id, role)
               VALUES (%s, %s, 'x', 't', %s, 'viewer')""",
            (user, f"{user}@example.com", org),
        )
        conn.commit()
    restored = []
    monkeypatch.setattr(member_roles, "assign_role_to_user", lambda *args: restored.append(args))
    # The permission store agrees with the role column.
    monkeypatch.setattr(member_roles, "get_user_roles_in_org", lambda user_id, _org: [_role(user_id)])
    yield org, user, restored
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM users WHERE org_id = %s", (org,))
        cur.execute("DELETE FROM organizations WHERE id = %s", (org,))
        conn.commit()


def _role(user):
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT role FROM users WHERE id = %s", (user,))
        return cur.fetchone()[0]


def test_the_role_column_takes_the_role_the_permissions_now_hold(member):
    org, user, restored = member
    assert change_member_role(org, user, lambda: "admin", keeps_admin=True) == "admin"
    assert _role(user) == "admin"
    assert restored == []


def test_someone_outside_the_organization_is_not_changed(member):
    org, user, _ = member
    change = MagicMock(return_value="admin")
    result = change_member_role("another-org", user, change, keeps_admin=True)
    assert result is None
    change.assert_not_called()
    assert _role(user) == "viewer"


def test_a_failed_change_leaves_both_stores_on_the_old_role(member):
    org, user, restored = member

    def fail():
        raise RuntimeError("policy store down")

    with pytest.raises(RuntimeError):
        change_member_role(org, user, fail, keeps_admin=True)
    assert _role(user) == "viewer"
    assert restored == [(user, "viewer", org)]


def test_a_failed_change_restores_the_role_the_row_holds_by_then(member, monkeypatch):
    # Another change went through between the failure and the restore: that one stands.
    org, user, restored = member

    def fail():
        raise RuntimeError("policy store down")

    def another_change_lands(conn):
        with db_pool.get_admin_connection() as other, other.cursor() as cur:
            cur.execute("UPDATE users SET role = 'editor' WHERE id = %s", (user,))
            other.commit()

    real = member_roles.permissions_follow_row
    monkeypatch.setattr(member_roles, "permissions_follow_row",
                        lambda *args, **kwargs: (another_change_lands(None), real(*args, **kwargs)))
    with pytest.raises(RuntimeError):
        change_member_role(org, user, fail, keeps_admin=True)
    assert restored == [(user, "editor", org)]


def test_someone_who_did_not_become_a_member_loses_the_role_they_were_given(member, monkeypatch):
    org, _, restored = member
    removed = []
    monkeypatch.setattr(member_roles, "remove_role_from_user", lambda *args: removed.append(args))
    member_roles.permissions_follow_row(org, "not-a-member", granted="admin")
    assert removed == [("not-a-member", "admin", org)]
    assert restored == []


def test_the_members_row_is_locked_until_the_role_is_recorded(member):
    # What an identity provider's email change waits on: it locks the row to read the role.
    org, user, _ = member
    seen = {}
    granting = threading.Event()

    def slow_grant():
        granting.set()  # the row is locked by now
        time.sleep(0.4)
        return "admin"

    def read_role():
        assert granting.wait(30)
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT role FROM users WHERE id = %s FOR UPDATE", (user,))
            seen["role"] = cur.fetchone()[0]
            conn.rollback()

    reader = threading.Thread(target=read_role)
    reader.start()
    change_member_role(org, user, slow_grant, keeps_admin=True)
    reader.join(timeout=30)
    assert seen["role"] == "admin"


def _make_admin(org, *users):
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        for user in users:
            cur.execute(
                """INSERT INTO users (id, email, password_hash, name, org_id, role)
                   VALUES (%s, %s, 'x', 't', %s, 'admin')
                   ON CONFLICT (id) DO UPDATE SET role = 'admin'""",
                (user, f"{user}@example.com", org),
            )
        conn.commit()


def test_the_last_admin_cannot_be_demoted(member):
    org, user, _ = member
    _make_admin(org, user)
    change = MagicMock(return_value="viewer")
    with pytest.raises(LastAdmin):
        change_member_role(org, user, change, keeps_admin=False)
    change.assert_not_called()
    assert _role(user) == "admin"


def test_an_admin_is_demoted_when_another_remains(member):
    org, user, _ = member
    _make_admin(org, user, str(uuid.uuid4()))
    assert change_member_role(org, user, lambda: "viewer", keeps_admin=False) == "viewer"


def test_two_admins_demoting_each_other_at_once_leave_one(member):
    org, first, _ = member
    second = str(uuid.uuid4())
    _make_admin(org, first, second)
    outcomes = []

    def demote(user):
        def slow_change():
            time.sleep(0.4)  # where the other demotion overlaps
            return "viewer"
        try:
            outcomes.append(change_member_role(org, user, slow_change, keeps_admin=False))
        except LastAdmin:
            outcomes.append("refused")
        except Exception as error:  # reported by the assertion below
            outcomes.append(repr(error))

    threads = [threading.Thread(target=demote, args=(user,)) for user in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(outcomes) == ["refused", "viewer"]
    assert sorted([_role(first), _role(second)]) == ["admin", "viewer"]


@pytest.mark.parametrize("admins, status, role", [(1, 409, "admin"), (2, 200, "viewer")])
def test_adding_someone_who_is_already_a_member_keeps_the_last_admin(member, monkeypatch, admins, status, role):
    # POST /api/orgs/members on a member changes their role, so it takes the role API's check.
    from flask import Flask

    from routes import org_routes

    org, user, _ = member
    _make_admin(org, user, *(str(uuid.uuid4()) for _ in range(admins - 1)))
    monkeypatch.setattr(org_routes, "get_org_id_from_request", lambda: org)
    monkeypatch.setattr(org_routes, "set_rls_context", lambda *args, **kwargs: org)
    for name in ("assign_role_to_user", "forget_org", "record_audit_event"):
        monkeypatch.setattr(org_routes, name, MagicMock())
    monkeypatch.setattr(org_routes.laptop_store, "revoke_if_demoted", MagicMock())
    with Flask(__name__).test_request_context(json={"userId": user, "role": "viewer"}):
        response = org_routes.add_member.__wrapped__("an-admin")
        assert (response[1] if isinstance(response, tuple) else response.status_code) == status
        assert _role(user) == role
        # Gone from the organization between the route's read and the lock: nothing is changed.
        monkeypatch.setattr(org_routes, "lock_for_role_change", lambda *args, **kwargs: False)
        assert org_routes.add_member.__wrapped__("an-admin")[1] == 404
        assert _role(user) == role


def test_a_role_stored_twice_is_left_once(aurora_schema):
    # Two whole-table saves at once could leave every row twice; Casbin then
    # removes nothing from the table and the member keeps the role.
    from utils.auth.enforcer import _DROP_DUPLICATE_ROLES

    rows = [("g", "u-1", "admin", "org-1")] * 3 + [
        ("g", "u-1", "viewer", "org-1"),
        ("g", "u-1", "admin", "org-2"), ("g", "u-1", "admin", "org-2"),   # another organization
        ("g", "u-2", "admin", "org-1"), ("g", "u-2", "admin", "org-1"),   # another member
        ("p", "u-1", "admin", "org-1"), ("p", "u-1", "admin", "org-1"),   # not a role
    ]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("""CREATE TEMP TABLE casbin_rule (id SERIAL PRIMARY KEY, ptype TEXT, v0 TEXT, v1 TEXT, v2 TEXT)
                       ON COMMIT DROP""")
        cur.executemany("INSERT INTO casbin_rule (ptype, v0, v1, v2) VALUES (%s, %s, %s, %s)", rows)
        cur.execute(_DROP_DUPLICATE_ROLES, ("u-1", "org-1"))
        cur.execute("SELECT ptype, v0, v1, v2 FROM casbin_rule ORDER BY id")
        left = cur.fetchall()
        conn.rollback()
    assert left == [rows[0]] + rows[3:]
