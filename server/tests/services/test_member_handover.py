"""What a removed member set up for the organization passes to an admin.

Runs the real ``remove_org_member`` against Postgres (skipped when it is not
reachable).
"""

import uuid

import pytest

from services import member_removal, member_roles
from services import member_handover
from services.member_handover import webhook_address_follows_owner, webhook_owner
from services.member_removal import remove_org_member
from utils.auth.service_tokens import token_digest
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool


@pytest.fixture
def org(aurora_schema, monkeypatch):
    """An organization with two admins (the first is the older) and a member."""
    org_id = str(uuid.uuid4())
    people = {name: f"{name}-{uuid.uuid4()}" for name in ("first_admin", "second_admin", "member")}
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, 'handover', %s)", (org_id, org_id))
        for age, (name, user_id) in enumerate(people.items()):
            cur.execute(
                """INSERT INTO users (id, email, password_hash, name, org_id, role, created_at)
                   VALUES (%s, %s, 'x', 't', %s, %s, NOW() - %s * INTERVAL '1 day')""",
                (user_id, f"{user_id}@example.com", org_id, "viewer" if name == "member" else "admin", 9 - age),
            )
        conn.commit()
    roles = {people["first_admin"]: ["admin"], people["second_admin"]: ["admin"]}
    monkeypatch.setattr(member_roles, "get_user_roles_in_org", lambda user, _org: roles.get(user, []))
    monkeypatch.setattr(member_removal, "get_user_roles_in_org", lambda user, _org: roles.get(user, []))
    monkeypatch.setattr(member_removal, "remove_role_from_user", lambda *_: None)
    yield org_id, people
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, people["first_admin"], org_id=org_id)
        for table in ("user_manual_vms", "rca_notification_emails", "user_preferences", "kubectl_agent_tokens",
                      "user_tokens", "org_sso_domains", "artifacts", "connected_repos",
                      "user_github_installations", "detection_questions"):
            cur.execute(f"DELETE FROM {table} WHERE org_id = %s", (org_id,))
        cur.execute("DELETE FROM users WHERE org_id = %s", (org_id,))
        cur.execute("DELETE FROM organizations WHERE id = %s", (org_id,))
        conn.commit()


def _add(org_id, user_id, vms=(), emails=()):
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, user_id, org_id=org_id)
        for name, address in vms:
            cur.execute(
                "INSERT INTO user_manual_vms (user_id, org_id, name, ip_address) VALUES (%s, %s, %s, %s)",
                (user_id, org_id, name, address),
            )
        for email in emails:
            cur.execute(
                "INSERT INTO rca_notification_emails (user_id, org_id, email, is_verified) VALUES (%s, %s, %s, TRUE)",
                (user_id, org_id, email),
            )
        conn.commit()


def _rows(org_id, viewer, table, column):
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, viewer, org_id=org_id)
        cur.execute(f"SELECT {column}, user_id FROM {table} WHERE org_id = %s ORDER BY {column}", (org_id,))
        return cur.fetchall()


def test_servers_and_report_addresses_pass_to_an_admin(org):
    org_id, people = org
    member, admin = people["member"], people["first_admin"]
    _add(org_id, member, vms=[("db", "10.0.0.5")],
         emails=["oncall@example.com", f"{member}@Example.com"])

    remove_org_member(org_id, member)

    assert _rows(org_id, admin, "user_manual_vms", "name") == [("db", admin)]
    # The team's address stays; the removed person's own does not.
    assert _rows(org_id, admin, "rca_notification_emails", "email") == [("oncall@example.com", admin)]


def test_only_an_address_the_organization_can_vouch_for_keeps_getting_reports(org):
    org_id, people = org
    member, admin, second = people["member"], people["first_admin"], people["second_admin"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO org_sso_domains (org_id, domain, verification_token, verified_at) "
                    "VALUES (%s, %s, 't', NOW()), (%s, 'claimed-only.test', 't', NULL)",
                    (org_id, f"{org_id}.test", org_id))
        conn.commit()
    _add(org_id, member, emails=[f"oncall@{org_id}.TEST", f"{second}@example.com".upper(),
                                 "me@personal.test", "me@claimed-only.test"])

    remove_org_member(org_id, member)

    # The second address of someone who is gone is not sent the organization's incidents.
    assert _rows(org_id, admin, "rca_notification_emails", "email, is_enabled") == [
        (f"{second}@example.com".upper(), True, admin),
        ("me@claimed-only.test", False, admin),
        ("me@personal.test", False, admin),
        (f"oncall@{org_id}.TEST", True, admin),
    ]


def test_an_onboarding_row_in_an_organization_they_left_does_not_block_removal(org, elsewhere):
    org_id, people = org
    member = people["member"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, 'elsewhere', %s)", (elsewhere, elsewhere))
        cur.execute("INSERT INTO onboarding_selections (org_id, user_id) VALUES (%s, %s)", (elsewhere, member))
        conn.commit()

    remove_org_member(org_id, member)  # raised a foreign key violation

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM users WHERE id = %s", (member,))
        assert cur.fetchone() is None


def test_a_server_the_admin_already_has_is_not_added_twice(org):
    org_id, people = org
    member, admin = people["member"], people["first_admin"]
    _add(org_id, admin, vms=[("db", "10.0.0.5")])
    _add(org_id, member, vms=[("db-again", "10.0.0.5"), ("cache", "10.0.0.6")])

    remove_org_member(org_id, member)

    assert _rows(org_id, admin, "user_manual_vms", "name") == [("cache", admin), ("db", admin)]


def test_a_webhook_address_follows_whoever_holds_the_connector(org):
    org_id, people = org
    member, first, second = people["member"], people["first_admin"], people["second_admin"]
    assert webhook_owner(member) == member

    remove_org_member(org_id, member)
    assert webhook_owner(member) == first

    # The admin who took it over leaves too: both addresses go to the one left.
    remove_org_member(org_id, first)
    assert webhook_owner(member) == second
    assert webhook_owner(first) == second
    assert webhook_owner(second) == second


def test_an_address_nobody_was_given_is_left_alone():
    assert webhook_owner("never-a-user") == "never-a-user"
    assert webhook_owner("") == ""
    assert webhook_owner("x" * 300) == "x" * 300


def test_a_lookup_that_fails_leaves_the_address_as_it_was(monkeypatch):
    def broken():
        raise RuntimeError("no database")

    monkeypatch.setattr(db_pool, "get_admin_connection", broken)
    assert webhook_owner("u-1") == "u-1"


def test_every_webhook_route_is_given_the_current_owner(monkeypatch):
    import flask

    app = flask.Flask(__name__)
    app.url_value_preprocessor(webhook_address_follows_owner)
    seen = []

    def view(user_id=None):
        seen.append(user_id)
        return "ok"

    app.add_url_rule("/datadog/webhook/<user_id>", "alert", view, methods=["POST"])
    app.add_url_rule("/grafana/alerts/webhook/<user_id>", "alerts", view, methods=["POST"])
    app.add_url_rule("/users/<user_id>", "user", view)
    app.add_url_rule("/health", "health", view)
    monkeypatch.setattr(member_handover, "webhook_owner", lambda user_id: {"gone": "admin"}.get(user_id, user_id))

    client = app.test_client()
    client.post("/datadog/webhook/gone")
    client.post("/grafana/alerts/webhook/gone")
    client.post("/datadog/webhook/still-here")
    # Only webhook addresses: nothing else may be answered for someone else.
    client.get("/users/gone")
    client.get("/health")
    assert seen == ["admin", "admin", "still-here", "gone", None]


def test_the_server_installs_it_for_all_routes():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "main_compute.py").read_text()
    assert "app.url_value_preprocessor(webhook_address_follows_owner)" in source


def test_with_no_other_admin_the_rows_go_with_the_member(org):
    # The role column names no admin but the one leaving: nobody to hand to.
    org_id, people = org
    member = people["member"]
    _add(org_id, member, vms=[("db", "10.0.0.5")], emails=["oncall@example.com"])
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE users SET role = 'viewer' WHERE org_id = %s", (org_id,))
        set_rls_context(cur, conn, member, org_id=org_id)
        member_handover.hand_over(cur, org_id, member, None)
        conn.commit()

    assert _rows(org_id, member, "user_manual_vms", "name") == []
    assert _rows(org_id, member, "rca_notification_emails", "email") == []
    assert webhook_owner(member) == member


def test_what_runs_before_a_removal_can_stop_it(org):
    org_id, people = org
    member = people["member"]
    seen = []

    class Refused(Exception):
        pass

    def refuse(cursor):
        seen.append(cursor)
        raise Refused()

    with pytest.raises(Refused):
        remove_org_member(org_id, member, before=refuse)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM users WHERE id = %s", (member,))
        assert cur.fetchone()[0] == 1
    assert len(seen) == 1

    remove_org_member(org_id, member, before=seen.append)
    assert len(seen) == 2
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM users WHERE id = %s", (member,))
        assert cur.fetchone()[0] == 0


def test_a_removal_that_is_committed_is_not_reported_as_failed(org, monkeypatch):
    org_id, people = org
    member = people["member"]

    tried = []

    def fail(*role):
        tried.append(role)
        raise RuntimeError("permission store unavailable")

    monkeypatch.setattr(member_removal, "get_user_roles_in_org", lambda *_: ["viewer"])
    monkeypatch.setattr(member_removal, "remove_role_from_user", fail)

    # The caller audits what is returned; an exception here would leave a removal nobody recorded.
    assert remove_org_member(org_id, member) == f"{member}@example.com"
    assert tried == [(member, "viewer", org_id)]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM users WHERE id = %s", (member,))
        assert cur.fetchone()[0] == 0


@pytest.mark.parametrize("refusal, status", [(None, 200), ("last_admin", 409), ("not_found", 404)])
def test_the_admin_apis_delete_is_the_same_removal(monkeypatch, refusal, status):
    # The second way a member is deleted (DELETE /admin/users/<id>) has no removal of its own.
    import flask

    from routes import admin_routes
    from services.member_removal import MemberRemovalRefused

    removed, audited = [], []

    def remove(org_id, user_id):
        if refusal:
            raise MemberRemovalRefused(refusal)
        removed.append((org_id, user_id))
        return "gone@example.com"

    monkeypatch.setattr(admin_routes, "remove_org_member", remove)
    monkeypatch.setattr(admin_routes, "get_org_id_from_request", lambda: "org-1")
    monkeypatch.setattr(admin_routes, "record_audit_event", lambda *a: audited.append(a[5]))
    monkeypatch.setattr(admin_routes, "connect_to_db_as_user",
                        lambda: pytest.fail("an organization's member is not deleted by this route itself"))

    with flask.Flask(__name__).test_request_context():
        _, got = admin_routes.delete_user.__wrapped__("admin", "gone")

    assert got == status
    assert removed == ([] if refusal else [("org-1", "gone")])
    assert audited == ([] if refusal else [{"email": "gone@example.com"}])


def test_the_admin_api_does_not_delete_the_caller():
    import flask

    from routes import admin_routes

    with flask.Flask(__name__).test_request_context():
        _, status = admin_routes.delete_user.__wrapped__("admin", "admin")
    assert status == 400


def test_the_admin_apis_delete_of_someone_in_no_organization(monkeypatch):
    import flask

    from routes import admin_routes

    monkeypatch.setattr(admin_routes, "get_org_id_from_request", lambda: None)
    monkeypatch.setattr(admin_routes, "remove_org_member", lambda *a: pytest.fail("there is no organization"))
    monkeypatch.setattr(admin_routes, "_delete_user_without_org", lambda admin, target: None)

    with flask.Flask(__name__).test_request_context():
        _, status = admin_routes.delete_user.__wrapped__("admin", "nobody")

    assert status == 404


def _move(user_id, old_org, new_org):
    """What accepting another organization's invitation does to the account."""
    from routes import org_routes

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, 'elsewhere', %s) ON CONFLICT DO NOTHING",
                    (new_org, new_org))
        set_rls_context(cur, conn, user_id, org_id=old_org)
        org_routes._hand_over_org_owned(cur, user_id, old_org)
        cur.execute("UPDATE users SET org_id = %s WHERE id = %s", (new_org, user_id))
        conn.commit()


# The second name takes the path that moves the leaver's data to the new organization.
@pytest.mark.parametrize("org_name", ["handover", "Default Organization"])
def test_what_an_admin_took_over_stays_when_they_join_another_organization(org, elsewhere, monkeypatch, org_name):
    from routes import org_routes

    monkeypatch.setattr(org_routes, "revoke_member_mcp_tokens", lambda *a: None)
    org_id, people = org
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE organizations SET name = %s WHERE id = %s", (org_name, org_id))
        conn.commit()
    member, first, second = people["member"], people["first_admin"], people["second_admin"]
    _add(org_id, member, vms=[("db", "10.0.0.5")], emails=[f"{second}@example.com", "me@personal.test"])
    token = token_digest(str(uuid.uuid4()))
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, member, org_id=org_id)
        cur.execute("INSERT INTO kubectl_agent_tokens (token, user_id, org_id, cluster_name) VALUES (%s, %s, %s, 'prod')",
                    (token, member, org_id))
        conn.commit()
    remove_org_member(org_id, member)
    assert _rows(org_id, first, "user_manual_vms", "ip_address") == [("10.0.0.5", first)]
    assert _rows(org_id, first, "kubectl_agent_tokens", "token") == [(token, first)]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, first, org_id=org_id)
        cur.execute("INSERT INTO user_tokens (user_id, org_id, provider) VALUES (%s, %s, 'aurora_ssh_k1'), (%s, %s, 'datadog'), "
                    "(%s, %s, 'railway') RETURNING id", (first, org_id) * 3)
        cur.execute("UPDATE user_manual_vms SET ssh_key_id = %s WHERE org_id = %s", (cur.fetchone()[0], org_id))
        cur.execute("INSERT INTO rca_notification_emails (user_id, org_id, email, is_verified) VALUES (%s, %s, %s, TRUE)",
                    (first, org_id, f"{first}@example.com"))
        # A runbook they were the last to save.
        cur.execute("INSERT INTO artifacts (user_id, org_id, title, content) VALUES (%s, %s, 'Runbook', 'steps') RETURNING id",
                    (first, org_id))
        cur.execute("INSERT INTO artifact_versions (artifact_id, user_id, org_id, content, version_number) "
                    "VALUES (%s, %s, %s, 'steps', 1)", (cur.fetchone()[0], first, org_id))
        conn.commit()

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, 'elsewhere', %s)", (elsewhere, elsewhere))
        set_rls_context(cur, conn, first, org_id=org_id)
        org_routes._transfer_user_to_org(cur, first, org_id, elsewhere, "viewer")
        conn.commit()

    assert _rows(org_id, second, "user_manual_vms", "ip_address") == [("10.0.0.5", second)]
    assert _rows(org_id, second, "kubectl_agent_tokens", "token") == [(token, second)]
    # The key the server connects with and the organization's alert source stayed; the leaver's
    # other credentials did not.
    assert _rows(org_id, second, "user_tokens", "provider") == [("aurora_ssh_k1", second), ("railway", second)]
    assert _rows(org_id, second, "artifacts", "title") == [("Runbook", second)]
    assert _rows(org_id, second, "artifact_versions", "version_number") == [(1, second)]
    # A member's report address stays on, the leaver's own goes, and one nobody vouches for is off.
    assert _rows(org_id, second, "rca_notification_emails", "email, is_enabled") == [
        ("me@personal.test", False, second), (f"{second}@example.com", True, second)]
    # Nothing of the old organization went along.
    for table in ("user_manual_vms", "kubectl_agent_tokens", "user_tokens", "rca_notification_emails",
                  "artifacts", "artifact_versions"):
        assert _rows(elsewhere, first, table, "id") == [], table


@pytest.fixture
def elsewhere():
    org_id = str(uuid.uuid4())
    yield org_id
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM users WHERE org_id = %s", (org_id,))
        cur.execute("DELETE FROM organizations WHERE id = %s", (org_id,))
        conn.commit()


def test_an_address_stays_in_its_organization_when_the_heir_moves(org, elsewhere):
    org_id, people = org
    member, first, second = people["member"], people["first_admin"], people["second_admin"]
    remove_org_member(org_id, member)
    assert webhook_owner(member) == first

    _move(first, org_id, elsewhere)

    # The alerts are the first organization's: they go to who is still in it.
    assert webhook_owner(member) == second


def test_an_address_never_delivers_into_another_organization(org, elsewhere):
    # The heir changed organization by a path that passed nothing on.
    org_id, people = org
    member, first = people["member"], people["first_admin"]
    remove_org_member(org_id, member)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, 'elsewhere', %s)", (elsewhere, elsewhere))
        cur.execute("UPDATE users SET org_id = %s WHERE id = %s", (elsewhere, first))
        conn.commit()

    assert webhook_owner(member) == member  # nobody: the route answers 404


def test_an_heirs_removal_leaves_other_organizations_rows_alone(org, elsewhere):
    org_id, people = org
    first, second = people["first_admin"], people["second_admin"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, 'elsewhere', %s)", (elsewhere, elsewhere))
        cur.execute("INSERT INTO removed_member_heirs (user_id, org_id, heir_user_id) VALUES ('gone-elsewhere', %s, %s)",
                    (elsewhere, first))
        conn.commit()

    remove_org_member(org_id, first)

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT heir_user_id FROM removed_member_heirs WHERE heir_user_id = %s", (second,))
        assert [row[0] for row in cur.fetchall()] == [second]  # only this organization's own row for `first`
        cur.execute("SELECT COUNT(*) FROM removed_member_heirs WHERE user_id = 'gone-elsewhere'")
        assert cur.fetchone()[0] == 0  # went with the account it pointed at, not to another organization's admin


def test_settings_the_member_was_last_to_save_stay_with_the_organization(org):
    org_id, people = org
    member, admin = people["member"], people["first_admin"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, member, org_id=org_id)
        cur.execute(
            "INSERT INTO user_preferences (user_id, org_id, preference_key, preference_value) VALUES (%s, %s, 'splunk_rca', 'true')",
            (member, org_id),
        )
        conn.commit()

    remove_org_member(org_id, member)

    assert _rows(org_id, admin, "user_preferences", "preference_key") == [("splunk_rca", admin)]


def test_a_members_own_address_goes_with_them_whoever_holds_the_row(org):
    org_id, people = org
    member, admin, second = people["member"], people["first_admin"], people["second_admin"]
    # Added by one admin, taken over by the other when that one left: no longer under anyone it names.
    _add(org_id, second, emails=[f"{member}@example.com", "oncall@example.com"])
    remove_org_member(org_id, second)
    assert _rows(org_id, admin, "rca_notification_emails", "email, is_enabled") == [
        (f"{member}@example.com", True, admin), ("oncall@example.com", False, admin)]

    remove_org_member(org_id, member)

    assert _rows(org_id, admin, "rca_notification_emails", "email") == [("oncall@example.com", admin)]


def _installation(cur):
    number = uuid.uuid4().int % 10**12
    cur.execute("INSERT INTO github_installations (installation_id, account_id, account_login, account_type, target_type) "
                "VALUES (%s, %s, 'acme', 'Organization', 'Organization')", (number, number))
    return number


def test_the_live_github_link_passes_to_an_admin_who_had_disconnected_theirs(org):
    # The admin's disconnected row is not a link: counted as one, the member's
    # live link was deleted with them and the organization was left with none.
    org_id, people = org
    member, admin = people["member"], people["first_admin"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, member, org_id=org_id)
        live, both_off = _installation(cur), _installation(cur)
        cur.execute("INSERT INTO user_github_installations (user_id, org_id, installation_id, repos_imported_at, disconnected_at) "
                    "VALUES (%s, %s, %s, NOW(), NULL), (%s, %s, %s, NULL, NOW()), "
                    "(%s, %s, %s, NULL, NOW()), (%s, %s, %s, NULL, NOW())",
                    (member, org_id, live, admin, org_id, live, member, org_id, both_off, admin, org_id, both_off))
        conn.commit()

    remove_org_member(org_id, member)

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, admin, org_id=org_id)
        cur.execute("SELECT installation_id, disconnected_at IS NULL, repos_imported_at IS NOT NULL "
                    "FROM user_github_installations WHERE user_id = %s AND org_id = %s", (admin, org_id))
        # What the admin disconnected and the member had not linked either stays disconnected.
        assert sorted(cur.fetchall()) == sorted([(live, True, True), (both_off, False, False)])
        cur.execute("DELETE FROM github_installations WHERE installation_id IN (%s, %s)", (live, both_off))
        conn.commit()


def test_repositories_and_the_github_link_pass_to_an_admin(org):
    org_id, people = org
    member, admin = people["member"], people["first_admin"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, member, org_id=org_id)
        only_theirs, shared = _installation(cur), _installation(cur)
        only_theirs, shared, unlinked = sorted([only_theirs, shared, _installation(cur)])
        cur.execute("INSERT INTO user_github_installations (user_id, org_id, installation_id, repos_imported_at, disconnected_at) "
                    "VALUES (%s, %s, %s, NOW(), NULL), (%s, %s, %s, NOW(), NULL), (%s, %s, %s, NULL, NULL), "
                    "(%s, %s, %s, NULL, NOW())",
                    (member, org_id, only_theirs, member, org_id, shared, admin, org_id, shared, member, org_id, unlinked))
        cur.execute("INSERT INTO connected_repos (user_id, org_id, provider, repo_full_name) VALUES "
                    "(%s, %s, 'github', 'acme/api'), (%s, %s, 'gitlab', 'acme/infra'), (%s, %s, 'github', 'acme/api'), "
                    "(%s, %s, 'bitbucket', 'acme/old')",
                    (member, org_id, member, org_id, admin, org_id, member, org_id))
        conn.commit()

    remove_org_member(org_id, member)

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, admin, org_id=org_id)
        # One link each, the admin's: theirs now knows the import the removed one had done.
        cur.execute("SELECT installation_id, user_id, repos_imported_at IS NOT NULL FROM user_github_installations "
                    "WHERE org_id = %s ORDER BY installation_id", (org_id,))
        # A link they had disconnected, and what came from a connection that is theirs alone, are not handed on.
        assert cur.fetchall() == [(only_theirs, admin, True), (shared, admin, True), (unlinked, member, False)]
        cur.execute("DELETE FROM github_installations WHERE installation_id IN (%s, %s, %s)", (only_theirs, shared, unlinked))
        conn.commit()
    assert _rows(org_id, admin, "connected_repos", "provider, repo_full_name") == [
        ("bitbucket", "acme/old", member), ("github", "acme/api", admin), ("gitlab", "acme/infra", admin)]


def test_a_question_whose_asker_left_waits_for_someone_to_ask_it_again(org):
    from services.detection import questions

    org_id, people = org
    member, admin = people["member"], people["first_admin"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, admin, org_id=org_id)
        cur.execute("INSERT INTO detection_questions (org_id, created_by, title, question, state) VALUES "
                    "(%s, 'gone', 'left', 'is it up?', 'live'), (%s, %s, 'stays', 'is it up?', 'live'), "
                    "(%s, 'gone', 'retired', 'is it up?', 'retired') RETURNING id, title", (org_id, org_id, member, org_id))
        ids = {title: str(question_id) for question_id, title in cur.fetchall()}
        # Not asked on schedule, and not in the way of the one that can be.
        assert questions.due(cur, org_id, 1) == [ids["stays"]]
        # Still on the page, for someone to read and ask.
        # Both stay on the page, and it says which one is waiting to be asked again.
        assert {q["title"]: q["asker_left"] for q in questions.list_for_page(cur, org_id)} == {"left": True, "stays": False}

        # Asking one that has its asker changes nothing; a retired one is nobody's to take.
        assert questions.take_over(cur, org_id, ids["stays"], admin) is False
        assert questions.take_over(cur, org_id, ids["retired"], admin) is False
        assert questions.take_over(cur, org_id, ids["left"], admin) is True
        cur.execute("SELECT title, created_by FROM detection_questions WHERE org_id = %s ORDER BY title", (org_id,))
        assert cur.fetchall() == [("left", admin), ("retired", "gone"), ("stays", member)]
        assert sorted(questions.due(cur, org_id, 5)) == sorted([ids["left"], ids["stays"]])
        conn.rollback()


def test_with_no_admin_to_take_it_nothing_is_kept_back_from_a_move(org):
    org_id, people = org
    admin = people["first_admin"]
    _add(org_id, admin, vms=[("db", "10.0.0.5")])
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, admin, org_id=org_id)
        cur.execute("UPDATE users SET role = 'viewer' WHERE id = %s", (people["second_admin"],))
        member_handover.keep_in_org(cur, org_id, admin)
        conn.commit()
    assert _rows(org_id, admin, "user_manual_vms", "name") == [("db", admin)]


def test_the_admin_api_deletes_an_account_in_no_organization(org, monkeypatch):
    from unittest.mock import MagicMock

    from routes import admin_routes
    from utils.db.db_utils import connect_to_db_as_admin

    org_id, people = org
    loner = f"loner-{uuid.uuid4()}"
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO users (id, email, password_hash, name) VALUES (%s, %s, 'x', 't')",
                    (loner, f"{loner}@example.com"))
        set_rls_context(cur, conn, people["first_admin"], org_id=org_id)
        cur.execute("INSERT INTO rca_notification_phones (user_id, org_id, phone) VALUES (%s, %s, '+15550100')",
                    (loner, org_id))
        conn.commit()
    enforcer = MagicMock()
    enforcer.get_roles_for_user.return_value = ["viewer"]
    bumped = []
    monkeypatch.setattr(admin_routes, "connect_to_db_as_user", connect_to_db_as_admin)
    monkeypatch.setattr(admin_routes, "reload_if_stale", lambda: bumped.append(0))
    monkeypatch.setattr(admin_routes, "get_enforcer", lambda: enforcer)
    monkeypatch.setattr(admin_routes, "increment_policy_version", lambda: bumped.append(1))

    # Someone who has an organization is not this function's to delete.
    assert admin_routes._delete_user_without_org(people["first_admin"], people["member"]) is None
    assert admin_routes._delete_user_without_org(people["first_admin"], loner) == f"{loner}@example.com"

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, people["first_admin"], org_id=org_id)
        cur.execute("SELECT (SELECT COUNT(*) FROM users WHERE id = %s), (SELECT COUNT(*) FROM users WHERE id = %s), "
                    "(SELECT COUNT(*) FROM rca_notification_phones WHERE user_id = %s)", (loner, people["member"], loner))
        assert cur.fetchone() == (0, 1, 0)
    enforcer.remove_grouping_policy.assert_called_once_with(loner, "viewer")
    enforcer.save_policy.assert_called_once_with()
    # Another worker's role changes are loaded before this one's are saved over them.
    assert bumped == [0, 1]


def test_accepting_an_invitation_holds_the_account_until_it_has_moved(org, elsewhere, monkeypatch):
    # The invitation is for an address. Were the account let go between the
    # comparison and the move, an identity provider could change the address
    # in between, and the account would move on an invitation that is not its.
    import flask
    import psycopg2

    from routes import org_routes

    org_id, people = org
    member = people["member"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, 'elsewhere', %s)", (elsewhere, elsewhere))
        cur.execute("INSERT INTO org_invitations (org_id, email, invited_by) VALUES (%s, %s, %s) RETURNING id",
                    (elsewhere, f"{member}@example.com", people["first_admin"]))
        invitation = cur.fetchone()[0]
        conn.commit()
    for name in ("assign_role_to_user", "remove_role_from_user", "record_audit_event", "revoke_member_mcp_tokens"):
        monkeypatch.setattr(org_routes, name, lambda *a, **k: None)
    monkeypatch.setattr(org_routes, "get_user_roles_in_org", lambda *a: [])
    move, blocked = org_routes._transfer_user_to_org, []

    def move_while_someone_else_writes(cursor, user_id, *rest, **more):
        with db_pool.get_admin_connection() as other, other.cursor() as cur:
            cur.execute("SET lock_timeout = '300ms'")
            try:
                cur.execute("UPDATE users SET email = 'someone-else@example.com' WHERE id = %s", (user_id,))
            except psycopg2.errors.LockNotAvailable:
                blocked.append(user_id)
            other.rollback()
            cur.execute("RESET lock_timeout")
            other.commit()
        return move(cursor, user_id, *rest, **more)

    monkeypatch.setattr(org_routes, "_transfer_user_to_org", move_while_someone_else_writes)

    with flask.Flask(__name__).test_request_context(json={"invitation_id": invitation}):
        response = org_routes.join_org.__wrapped__(member)

    assert blocked == [member]
    assert response.get_json()["role"] == "viewer"
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT org_id, email FROM users WHERE id = %s", (member,))
        assert cur.fetchone() == (elsewhere, f"{member}@example.com")
        cur.execute("DELETE FROM org_invitations WHERE id = %s", (invitation,))
        conn.commit()


def test_a_removal_waits_for_a_move_in_progress_and_then_changes_nothing(org, elsewhere):
    # Someone accepting another organization's invitation holds their account
    # locked. A removal that read it unlocked would hand their things over,
    # write where their webhook addresses go, find nobody to delete, and commit.
    import threading

    from services.member_removal import MemberRemovalRefused

    org_id, people = org
    member = people["member"]
    _add(org_id, member, vms=[("db", "10.0.0.5")])
    outcome = []

    def remove():
        try:
            outcome.append(remove_org_member(org_id, member))
        except MemberRemovalRefused as refused:
            outcome.append(refused.code)

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO organizations (id, name, slug) VALUES (%s, 'elsewhere', %s)", (elsewhere, elsewhere))
        conn.commit()
        cur.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (member,))
        removal = threading.Thread(target=remove)
        removal.start()
        removal.join(timeout=1)
        assert removal.is_alive()  # waiting for the move
        assert outcome == []
        cur.execute("UPDATE users SET org_id = %s WHERE id = %s", (elsewhere, member))
        conn.commit()
    removal.join(timeout=10)

    assert outcome == ["not_found"]
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM removed_member_heirs WHERE user_id = %s", (member,))
        assert cur.fetchone()[0] == 0
    assert _rows(org_id, people["first_admin"], "user_manual_vms", "name") == [("db", member)]
