"""Runs Aurora starts itself use the Aurora team's connector rules, open by default."""

import pytest

from utils.auth import connector_access as ca
from utils.auth.connector_access import Grant

ALERT = {"source": "grafana"}
ASKED = {"source": "slack"}


@pytest.fixture
def rules(monkeypatch):
    """Rules saved for Aurora. The account's own access is limited to nothing."""
    saved = []
    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, team: saved if team == "aurora" else [])
    monkeypatch.setattr(ca, "load_grants", lambda _uid: [Grant("aws", "", "", ca.RESTRICTED_MARKER)])
    monkeypatch.setattr(ca, "load_team_rules", lambda _uid: (set(), []))
    monkeypatch.setattr(ca, "_roles_for", lambda _uid: ["viewer"])
    return saved


def test_by_default_aurora_may_use_a_connector_limited_for_everyone(rules):
    assert ca.may_use("u1", "aws") is False
    with ca.pin_run_access("u1", ALERT):
        assert ca.may_use("u1", "aws") is True
        assert ca.credentials_for_user("u1", "aws") is None  # not limited at all
    assert ca.may_use("u1", "aws") is False


def test_an_admins_rule_limits_aurora_and_only_that_connector(rules):
    rules.append(Grant("aws", "", "", ca.RESTRICTED_MARKER, "aurora"))
    rules.append(Grant("gcp", "p1", "read", "admin", "aurora"))
    with ca.pin_run_access("u1", ALERT):
        assert ca.may_use("u1", "aws") is False
        assert ca.credentials_for_user("u1", "gcp", "p1") == frozenset({"read"})
        assert ca.may_use("u1", "gcp", "p2") is False
        assert ca.may_use("u1", "github") is True
        assert ca.denial_text("u1", "aws").startswith(
            "Aurora doesn't have access to aws when it runs by itself. Ask an admin")


@pytest.mark.parametrize("meta", [
    ASKED,
    {"source": "chat_messages_route", "mode": "agent"},
    {"source": "monitor_question", "trigger": "manual"},
    {"source": "prediscovery", "trigger": "new_connector"},
    {"source": "action", "trigger": "new_connector"},
    # Aurora started these, but somebody wrote what they do.
    {"source": "action", "trigger": "schedule"},
    {"source": "action", "trigger": "on_incident"},
    {"source": "monitor_checks"},  # the fixer of a monitor's checks
    {"source": "monitor_question", "trigger": "schedule"},
    {"source": "chat", "by_aurora": True},  # the investigation of an incident one opened
])
def test_a_run_a_person_asked_for_or_wrote_keeps_the_accounts_access(rules, meta):
    with ca.pin_run_access("u1", meta):
        assert ca.may_use("u1", "aws") is False
        assert ca.running_as_aurora() is False


def test_an_investigation_started_inside_auroras_own_run_keeps_auroras_access(rules):
    with ca.pin_run_access("u1", {"source": "chat", "access_as": "aurora"}):
        assert ca.may_use("u1", "aws") is True


def test_a_slack_guest_is_still_a_viewer(rules):
    with ca.pin_run_access("u1", {"source": "slack", "access_as": "general_viewer"}):
        assert ca.pinned_roles() == ["viewer"]
        assert ca.may_use("u1", "aws") is False


def test_a_look_into_something_said_in_a_channel_sees_what_any_member_may(rules):
    from services.detection.chat_intake import _meta
    from utils.run_identity import started_by_aurora

    meta = _meta({"id": "r1"})
    assert started_by_aurora(meta) is True  # the audit log still names Aurora
    with ca.pin_run_access("u1", meta):
        assert ca.pinned_roles() == ["viewer"]
        assert ca.running_as_aurora() is False
        assert ca.may_use("u1", "aws") is False
        assert ca.may_use("u1", "github") is True


def test_a_failed_rule_read_denies(rules, monkeypatch):
    def fail(*_a):
        raise ca.GrantLoadError("down")

    monkeypatch.setattr(ca, "load_team_grants", fail)
    with ca.pin_run_access("u1", ALERT):
        assert ca.may_use("u1", "github") is False


def test_aurora_is_not_taken_for_a_slack_guest(rules):
    """Memory and audit checks keep using the account; the prompt names nobody."""
    with ca.pin_run_access("u1", ALERT):
        assert ca.pinned_roles() is None
        assert ca.describe_caller("u1") == "Aurora started this run by itself. No person is asking."


def test_settings_start_open_and_go_back_to_open():
    from routes.connector_access import _general_grants, _plan_save

    general = _general_grants("u1", "aurora")
    assert general == []
    entry = {"scopes": [{"id": "", "credentials": [{"id": ""}]}]}
    store, rows = _plan_save("aws", entry, general, True, [], "aurora")
    assert store is True
    assert [(g.role, g.team_id) for g in rows] == [(ca.RESTRICTED_MARKER, "aurora")]
    store, _rows = _plan_save("aws", entry, general, False, [], "aurora")
    assert store is False


# --- a run of Aurora's that a person asked for ---------------------------------------------------

BY_EDITOR = {"source": "auto_monitors", "trigger": "asked", "asked_by": "editor"}
UNASKED = {"source": "auto_monitors", "trigger": "discovery"}


@pytest.fixture
def team(monkeypatch):
    """Nothing is limited for everyone. The editor's team may not use aws, and may only read gcp p1."""
    saved = []
    theirs = [Grant("aws", "", "", ca.RESTRICTED_MARKER, "t1"), Grant("gcp", "p1", "read", "editor", "t1")]
    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, team: saved if team == "aurora" else [])
    monkeypatch.setattr(ca, "load_grants", lambda _uid: [])
    monkeypatch.setattr(ca, "load_team_rules", lambda uid: ({"t1"}, theirs) if uid == "editor" else (set(), []))
    monkeypatch.setattr(ca, "_roles_for", lambda _uid: ["editor"])
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user",
                        lambda uid, fresh=False: None if uid == "left the org" else "org-1")
    return saved


def test_a_run_for_someone_who_left_since_may_use_nothing(team):
    # They have no grants to read any more, which must not look like "nothing is limited for them".
    with ca.pin_run_access("admin", {**BY_EDITOR, "asked_by": "left the org"}):
        assert ca.may_use("admin", "github") is False
        assert ca.may_use("admin", "aws") is False
        assert ca.granted_scopes(ca.access_for("admin"), "gcp") == []


def test_whether_the_asker_left_is_read_fresh_and_not_from_the_cache(team, monkeypatch):
    # The cache still has them in the organization; the database no longer does.
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user",
                        lambda uid, fresh=False: None if uid == "editor" and fresh else "org-1")
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.may_use("admin", "github") is False


def test_a_run_whose_own_organization_cannot_be_read_may_use_nothing(team, monkeypatch):
    # Neither side has an organization: that must not count as the two being in the same one.
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda uid, fresh=False: None)
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.may_use("admin", "github") is False


def test_a_run_a_person_asked_aurora_for_reads_nothing_that_person_may_not(team):
    with ca.pin_run_access("admin", UNASKED):
        assert ca.may_use("admin", "aws") is True
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.may_use("admin", "aws") is False
        assert ca.credentials_for_user("admin", "gcp", "p1") == frozenset({"read"})
        assert ca.may_use("admin", "gcp", "p2") is False
        assert ca.may_use("admin", "github") is True
        # Aurora itself is not limited here: the refusal must not say it is.
        assert ca.denial_text("admin", "aws").startswith("This run may not use aws: it reads only what both Aurora and the person")
        # Still Aurora's run: no personal memory, and role checks stay with the account it runs as.
        assert ca.running_as_aurora() is True
        assert ca.pinned_roles() is None
    # Someone nothing is limited for gets what Aurora has.
    with ca.pin_run_access("admin", {**BY_EDITOR, "asked_by": "another admin"}):
        assert ca.may_use("admin", "aws") is True


def test_what_an_admin_limited_for_aurora_stays_limited_whoever_asks(team):
    team.append(Grant("github", "", "", ca.RESTRICTED_MARKER, "aurora"))
    team.append(Grant("gcp", "p1", "write", "admin", "aurora"))
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.may_use("admin", "github") is False
        # Aurora may write p1 and the editor may read it: nothing is allowed to both.
        assert ca.credentials_for_user("admin", "gcp", "p1") == frozenset()
        assert ca.may_use("admin", "aws") is False
    with ca.pin_run_access("admin", {**BY_EDITOR, "asked_by": "another admin"}):
        assert ca.credentials_for_user("admin", "gcp", "p1") == frozenset({"write"})


def test_an_asked_run_is_denied_everything_when_the_asker_s_access_cannot_be_read(team, monkeypatch):
    def broken(uid):
        raise ca.GrantLoadError("db down")

    monkeypatch.setattr(ca, "load_team_rules", broken)
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.may_use("admin", "github") is False
        assert ca.connector_access_cache_token() == "unavailable"


def test_tools_built_for_an_asked_run_are_not_reused_for_one_nobody_asked_for(team):
    with ca.pin_run_access("admin", UNASKED):
        unasked = ca.connector_access_cache_token()
    with ca.pin_run_access("admin", BY_EDITOR):
        asked = ca.connector_access_cache_token()
    assert asked != unasked
    # Nor for another person with the same grants: their laptops differ.
    with ca.pin_run_access("admin", {**BY_EDITOR, "asked_by": "admin-2"}):
        for_another = ca.connector_access_cache_token()
    with ca.pin_run_access("admin", {**BY_EDITOR, "asked_by": "admin-3"}):
        assert ca.connector_access_cache_token() != for_another


def test_the_one_who_asked_is_read_from_their_own_grants_even_when_an_access_is_pinned(team):
    token = ca.push_connector_access(ca.aurora_access("admin"))
    try:
        assert ca.run_access("admin", BY_EDITOR).may_use("aws") is False
    finally:
        ca.pop_connector_access(token)


def test_a_run_started_from_inside_an_asked_run_is_held_to_the_same_person(team):
    with ca.pin_run_access("admin", UNASKED):
        assert ca.pinned_asker() == ""
    with ca.pin_run_access("admin", UNASKED):
        assert ca.aurora_run_marks() == {"access_as": "aurora", "nobody": True}
    with ca.pin_run_access("admin", ALERT):
        assert ca.aurora_run_marks() == {"access_as": "aurora"}
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.pinned_asker() == "editor"
        assert ca.aurora_run_marks() == {"access_as": "aurora", "asked_by": "editor"}
    assert ca.pinned_asker() == ""
    # What trigger_rca writes for the investigation it starts from such a run.
    with ca.pin_run_access("admin", {"source": "chat", "access_as": "aurora", "asked_by": "editor"}):
        assert ca.may_use("admin", "aws") is False
        assert ca.running_as_aurora() is True
    with ca.pin_run_access("admin", {"source": "chat", "access_as": "aurora"}):
        assert ca.may_use("admin", "aws") is True
    # A person's own run is not widened or narrowed by the word.
    with ca.pin_run_access("admin", {"source": "chat", "asked_by": "editor"}):
        assert ca.running_as_aurora() is False


@pytest.mark.parametrize("auroras, expected", [
    # Aurora may use every project and the editor only p1: p1.
    ([Grant("gcp", "", "read", "admin", "aurora")], ["p1"]),
    # Not limited for Aurora at all: the editor's list.
    ([], ["p1"]),
    ([Grant("gcp", "p1", "read", "admin", "aurora"), Grant("gcp", "p2", "read", "admin", "aurora")], ["p1"]),
    ([Grant("gcp", "p2", "read", "admin", "aurora")], []),
    # Both hold p1, with different credentials: neither can use it in this run.
    ([Grant("gcp", "p1", "write", "admin", "aurora"), Grant("gcp", "p2", "read", "admin", "aurora")], []),
    # Every project for Aurora, with a credential the editor does not hold anywhere.
    ([Grant("gcp", "", "write", "admin", "aurora")], []),
])
def test_the_projects_an_asked_run_may_log_in_to_are_the_ones_both_may_use(team, auroras, expected):
    from chat.backend.agent.tools.cloud_exec_tool import gcp_login_project

    team.extend(auroras)
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.granted_scopes(ca.access_for("admin"), "gcp") == expected
        # A command that names no project never gets a login for one the asker may not use.
        project, denied = gcp_login_project("admin", "gcloud compute instances list")
        assert project == ("p1" if expected else None)
        assert (denied is None) == bool(expected)
        project, denied = gcp_login_project("admin", "gcloud compute instances list", "p2")
        assert project is None
        assert denied
        assert gcp_login_project("admin", "gcloud compute instances list --project p2")[0] is None
    with ca.pin_run_access("admin", {**BY_EDITOR, "asked_by": "another admin"}):
        assert ca.granted_scopes(ca.access_for("admin"), "gcp") == (None if not auroras else [g.scope_id for g in auroras])


def test_an_asker_who_may_use_every_project_leaves_aurora_s_own_list_standing(team, monkeypatch):
    every = [Grant("gcp", "", "read", "editor", "t1")]
    monkeypatch.setattr(ca, "load_team_rules", lambda uid: ({"t1"}, every) if uid == "editor" else (set(), []))
    team.extend([Grant("gcp", "p1", "read", "admin", "aurora"), Grant("gcp", "p2", "read", "admin", "aurora")])
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.granted_scopes(ca.access_for("admin"), "gcp") == ["p1", "p2"]


@pytest.mark.parametrize("auroras, expected", [
    # Both hold every project with the same credential: every project.
    ([Grant("gcp", "", "read", "admin", "aurora")], [""]),
    # With different ones: none, and not "every project" either.
    ([Grant("gcp", "", "write", "admin", "aurora")], []),
    # Aurora writes only in p1, and so does the asker through "every project": p1 alone.
    ([Grant("gcp", "", "write", "admin", "aurora"), Grant("gcp", "p1", "read", "admin", "aurora")], ["p1"]),
])
def test_every_project_stands_only_when_both_hold_it_with_a_shared_credential(team, monkeypatch, auroras, expected):
    every = [Grant("gcp", "", "read", "editor", "t1")]
    monkeypatch.setattr(ca, "load_team_rules", lambda uid: ({"t1"}, every) if uid == "editor" else (set(), []))
    team.extend(auroras)
    with ca.pin_run_access("admin", BY_EDITOR):
        assert ca.granted_scopes(ca.access_for("admin"), "gcp") == expected


# --- a run of a monitor --------------------------------------------------------------------------

MONITOR_RUN = {"source": "action", "trigger": "schedule", "action_id": "a1"}


@pytest.mark.parametrize("org_id, error", [(None, None), ("org-1", RuntimeError("db down"))])
def test_a_run_whose_maker_cannot_be_read_gets_only_what_both_aurora_and_the_owner_may_use(team, monkeypatch, org_id, error):
    from unittest.mock import MagicMock
    from utils.db import connection_pool

    conn = MagicMock()
    conn.__enter__.return_value.cursor.return_value.__enter__.return_value.execute.side_effect = error
    monkeypatch.setattr(connection_pool.db_pool, "get_admin_connection", lambda: conn)
    monkeypatch.setattr("utils.auth.stateless_auth.set_rls_context", lambda *a, **k: org_id)
    team.append(Grant("github", "", "", ca.RESTRICTED_MARKER, "aurora"))
    with ca.pin_run_access("editor", MONITOR_RUN):
        assert ca.may_use("editor", "github") is False  # limited for Aurora
        assert ca.may_use("editor", "aws") is False     # limited for the owner
        assert ca.may_use("editor", "slack") is True
        # Nor does the owner's role count, here or in the investigation this run opens.
        assert ca.role_account("editor") == ca.pinned_asker() == ""
        marks = {"source": "chat", **ca.aurora_run_marks()}
    with ca.pin_run_access("editor", marks):
        assert [ca.may_use("editor", c) for c in ("github", "aws", "slack")] == [False, False, True]
        assert ca.role_account("editor") == ""


def test_who_made_a_monitor_is_not_asked_for_other_runs(team, monkeypatch):
    monkeypatch.setattr(ca, "_made_by_aurora", lambda *_a: pytest.fail("looked up"))
    for meta in (None, {}, {"source": "action"}, {"source": "slack", "action_id": "a1"},
                 {"source": "monitor_question", "trigger": "schedule", "action_id": "a1"}):
        assert ca.run_access("admin", meta) is None


# --- whose role counts ---------------------------------------------------------------------------

def _roles(monkeypatch, **by_user):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda uid, _org: [by_user[uid]])
    monkeypatch.setattr("utils.auth.viewer_run.org_allows_editor_audit", lambda _org: False)
    monkeypatch.setattr("utils.auth.viewer_run._memory_switch", lambda _org, _role: False)


def test_a_run_a_person_asked_for_is_held_to_their_role_not_the_admin_s_it_runs_as(team, monkeypatch):
    from utils.auth.viewer_run import may_audit_chats, memory_edit_refusal

    _roles(monkeypatch, admin="admin", editor="editor", other="admin")
    with ca.pin_run_access("admin", BY_EDITOR):
        assert may_audit_chats("admin", "org-1") is False
        assert memory_edit_refusal("admin", "org-1")[0] == "MEMORY_EDIT_DENIED"
    with ca.pin_run_access("admin", {**BY_EDITOR, "asked_by": "other"}):
        assert may_audit_chats("admin", "org-1") is True
        assert memory_edit_refusal("admin", "org-1") is None


def test_nobody_s_role_counts_in_a_run_nobody_asked_for(team, monkeypatch):
    from utils.auth.viewer_run import may_audit_chats, memory_edit_refusal

    _roles(monkeypatch, admin="admin")
    with ca.pin_run_access("admin", UNASKED):
        assert ca.role_account("admin") == ""
        assert may_audit_chats("admin", "org-1") is False
        assert memory_edit_refusal("admin", "org-1")[0] == "MEMORY_EDIT_DENIED"
        unasked = ca.connector_access_cache_token()
    # An alert's investigation is as before, and never shares the other's list of tools.
    with ca.pin_run_access("admin", ALERT):
        assert may_audit_chats("admin", "org-1") is True
        assert memory_edit_refusal("admin", "org-1") is None
        assert ca.connector_access_cache_token() != unasked


def test_the_investigation_a_monitor_aurora_made_opens_has_nobody_s_role_either(team, monkeypatch):
    from chat.backend.agent.tools import laptop_tool
    from utils.auth.viewer_run import may_audit_chats, memory_edit_refusal

    _roles(monkeypatch, admin="admin")
    monkeypatch.setattr(ca, "_made_by_aurora", lambda *_a: True)
    with ca.pin_run_access("admin", MONITOR_RUN):
        opened = {"source": "chat", "by_aurora": True, **ca.aurora_run_marks()}
    with ca.pin_run_access("admin", opened):
        assert ca.running_as_aurora() is True
        assert may_audit_chats("admin", "org-1") is False
        assert memory_edit_refusal("admin", "org-1")[0] == "MEMORY_EDIT_DENIED"
        assert laptop_tool._whose("admin") == ""
    # One opened from an alert's investigation is as before.
    with ca.pin_run_access("admin", ALERT):
        opened = {"source": "chat", "by_aurora": True, **ca.aurora_run_marks()}
    with ca.pin_run_access("admin", opened):
        assert may_audit_chats("admin", "org-1") is True
        assert laptop_tool._whose("admin") == "admin"
