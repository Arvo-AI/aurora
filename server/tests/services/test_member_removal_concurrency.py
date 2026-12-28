"""Two removals at once must not take an organization's last two admins.

Runs the real ``remove_org_member`` on two connections against Postgres
(skipped when it is not reachable): the last-admin rule is only as good as the
lock that holds from the count to the delete.
"""

import threading
import time
import uuid

import pytest

from services import member_removal, member_roles
from services.member_removal import LAST_ADMIN, MemberRemovalRefused, remove_org_member
from utils.db.connection_pool import db_pool


@pytest.fixture
def two_admin_org(aurora_schema, monkeypatch):
    org, admins = str(uuid.uuid4()), [str(uuid.uuid4()), str(uuid.uuid4())]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, %s, %s)", (org, "two-admins", org))
        for admin in admins:
            cur.execute(
                """INSERT INTO users (id, email, password_hash, name, org_id, role)
                   VALUES (%s, %s, 'x', 't', %s, 'admin')""",
                (admin, f"{admin}@example.com", org),
            )
        conn.commit()
    # Roles live in Casbin, which this test stands in for.
    monkeypatch.setattr(member_roles, "get_user_roles_in_org", lambda *_: ["admin"])
    monkeypatch.setattr(member_removal, "get_user_roles_in_org", lambda *_: ["admin"])
    monkeypatch.setattr(member_removal, "remove_role_from_user", lambda *_: None)
    yield org, admins
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM users WHERE org_id = %s", (org,))
        cur.execute("DELETE FROM organizations WHERE id = %s", (org,))
        conn.commit()


def test_overlapping_removals_leave_one_admin(two_admin_org, monkeypatch):
    org, admins = two_admin_org
    real_reassign = member_removal.reassign_actions_to_admin

    def slow_reassign(*args, **kwargs):
        # Between the last-admin check and the delete: where the other removal overlaps.
        time.sleep(0.5)
        return real_reassign(*args, **kwargs)

    monkeypatch.setattr(member_removal, "reassign_actions_to_admin", slow_reassign)
    outcomes = {}

    def remove(admin):
        try:
            remove_org_member(org, admin)
            outcomes[admin] = "removed"
        except MemberRemovalRefused as refused:
            outcomes[admin] = refused.code
        except Exception as error:  # reported by the assertion below
            outcomes[admin] = repr(error)

    threads = [threading.Thread(target=remove, args=(admin,)) for admin in admins]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(outcomes.values()) == [LAST_ADMIN, "removed"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM users WHERE org_id = %s AND role = 'admin'", (org,))
        assert cur.fetchone()[0] == 1


def test_an_admin_the_permission_store_does_not_know_is_not_the_one_left(two_admin_org, monkeypatch):
    # The role column says both are admins; only the first can act as one.
    org, admins = two_admin_org
    monkeypatch.setattr(member_roles, "get_user_roles_in_org",
                        lambda user, _org: ["admin"] if user == admins[0] else [])
    with pytest.raises(MemberRemovalRefused) as refused:
        remove_org_member(org, admins[0])
    assert refused.value.code == LAST_ADMIN
    remove_org_member(org, admins[1])


def test_a_pending_invitation_to_the_removed_member_does_not_survive(two_admin_org):
    # Left pending, it would let them register again and rejoin with its role.
    org, admins = two_admin_org
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO org_invitations (org_id, email, role, invited_by, status)
               VALUES (%s, %s, 'admin', %s, 'pending'), (%s, 'someone.else@example.com', 'viewer', %s, 'pending')""",
            (org, f"{admins[1]}@Example.com", admins[0], org, admins[0]),
        )
        conn.commit()
    remove_org_member(org, admins[1])
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT email, status FROM org_invitations WHERE org_id = %s ORDER BY status", (org,))
        assert cur.fetchall() == [(f"{admins[1]}@Example.com", "expired"), ("someone.else@example.com", "pending")]
        cur.execute("DELETE FROM org_invitations WHERE org_id = %s", (org,))
        conn.commit()
