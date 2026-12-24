import pytest

from utils.auth.connector_access import Access, pin_sender_access
from utils.auth.viewer_run import (
    flag_enabled,
    message_starts_chat,
    org_allows_viewers,
    slack_caller_may_run,
    memory_edit_refusal,
    viewer_may_run,
    viewer_only,
)


def test_missing_preference_uses_the_default():
    assert flag_enabled(None, False) is False
    assert flag_enabled(None, True) is True


def test_only_an_explicit_false_turns_a_flag_off():
    assert flag_enabled("false", True) is False
    assert flag_enabled("true", False) is True
    assert flag_enabled("no", True) is False


def test_an_action_with_no_question_still_starts_a_chat():
    assert message_starts_chat("", {"trigger_action": "act-1"}) is True
    assert message_starts_chat("", {"direct_tool_call": {"name": "cloud_exec"}}) is True
    assert message_starts_chat("", {}) is False
    assert message_starts_chat("", {"trigger_rca": True}) is True
    assert message_starts_chat("", {"attachments": [{"name": "log.txt"}]}) is True


def test_unlinked_slack_member_is_not_treated_as_a_viewer_here():
    # Guests are allowed only by the Slack manage toggle, before this check.
    assert slack_caller_may_run("org", "uid", unlinked=True) is False


def test_editor_and_admin_are_not_viewer_only():
    assert viewer_only(["viewer"]) is True
    assert viewer_only(["editor"]) is False
    assert viewer_only(["admin"]) is False
    assert viewer_only(["viewer", "editor"]) is False
    assert viewer_only([]) is False


def test_viewers_modify_memory_only_when_the_org_allows(monkeypatch):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: ["viewer"])
    _memory_switches(monkeypatch, viewer=False)
    assert memory_edit_refusal("uid", "org") is not None
    _memory_switches(monkeypatch, viewer=True)
    assert memory_edit_refusal("uid", "org") is None


def test_editors_modify_memory_only_when_the_org_allows(monkeypatch):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: ["editor"])
    _memory_switches(monkeypatch, editor=False)
    assert memory_edit_refusal("uid", "org") is not None
    _memory_switches(monkeypatch, editor=True)
    assert memory_edit_refusal("uid", "org") is None


def test_a_user_with_no_role_cannot_modify_memory(monkeypatch):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: [])
    assert memory_edit_refusal("uid", "org") is not None


def test_unset_viewer_chat_stays_on(monkeypatch):
    seen = {}

    def _flag(_org, key, default=False):
        seen["key"] = key
        seen["default"] = default
        return default

    monkeypatch.setattr("utils.auth.viewer_run._org_flag", _flag)
    assert org_allows_viewers("org") is True
    assert seen == {"key": "viewer_can_chat", "default": True}


def test_a_user_with_no_role_cannot_chat(monkeypatch):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: [])
    assert viewer_may_run("uid", "org") is False


def test_a_pinned_slack_guest_is_a_viewer_even_when_the_session_user_is_an_admin(monkeypatch):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda *_a, **_k: ["admin"])
    monkeypatch.setattr("utils.auth.viewer_run.org_allows_memory_edits", lambda _org: False)
    monkeypatch.setattr(
        "utils.auth.connector_access.general_viewer_access",
        lambda _uid: Access([], ["viewer"]),
    )
    with pin_sender_access("admin-uid", "general_viewer"):
        assert memory_edit_refusal("admin-uid", "org") is not None
    # The pin ends with the chat, so the same user is an admin again.
    assert memory_edit_refusal("admin-uid", "org") is None
    with pin_sender_access("admin-uid", None):
        assert memory_edit_refusal("admin-uid", "org") is None


def test_a_pinned_viewer_can_edit_when_the_org_allows(monkeypatch):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda *_a, **_k: ["admin"])
    _memory_switches(monkeypatch, viewer=True)
    monkeypatch.setattr(
        "utils.auth.connector_access.general_viewer_access",
        lambda _uid: Access([], ["viewer"]),
    )
    with pin_sender_access("admin-uid", "general_viewer"):
        assert memory_edit_refusal("admin-uid", "org") is None


def test_admins_always_modify_memory(monkeypatch):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: ["admin"])

    def _unexpected(*_a, **_k):
        raise AssertionError("admin should not read a memory switch")

    monkeypatch.setattr("utils.auth.viewer_run._org_flag_state", _unexpected)
    assert memory_edit_refusal("uid", "org") is None


def _memory_switches(monkeypatch, **values):
    """Stub the stored memory switches. A value of None simulates a failed read."""
    keys = {"viewer": "viewer_can_edit_memory", "editor": "editor_can_edit_memory"}
    by_key = {keys[name]: value for name, value in values.items()}
    monkeypatch.setattr(
        "utils.auth.viewer_run._org_flag_state",
        lambda _org, key, default=False: by_key.get(key, default),
    )


def test_memory_refusal_names_the_viewer_role_and_switch(monkeypatch):
    from utils.auth.viewer_run import memory_edit_refusal

    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: ["viewer"])
    _memory_switches(monkeypatch, viewer=False)
    assert memory_edit_refusal("uid", "org")[1] == (
        "You don't have access to modify memories as a viewer. Ask an admin to change this "
        "permission in org Settings, on the Access tab. The switch is 'Viewers can modify memories'."
    )
    _memory_switches(monkeypatch, viewer=True)
    assert memory_edit_refusal("uid", "org") is None


def test_memory_refusal_names_the_editor_switch(monkeypatch):
    from utils.auth.viewer_run import memory_edit_refusal

    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: ["editor"])
    _memory_switches(monkeypatch, editor=False)
    reason = memory_edit_refusal("uid", "org")[1]
    assert reason.startswith("You don't have access to modify memories as an editor.")
    assert reason.endswith("The switch is 'Editors can modify memories'.")
    # Unset stays on for editors.
    _memory_switches(monkeypatch)
    assert memory_edit_refusal("uid", "org") is None


def test_memory_refusal_explains_a_slack_guest(monkeypatch):
    from utils.auth.viewer_run import memory_edit_refusal

    # The connector owner is an admin, but the guest pin is what counts.
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: ["admin"])
    _memory_switches(monkeypatch, viewer=False)
    monkeypatch.setattr(
        "utils.auth.connector_access.general_viewer_access",
        lambda _uid: Access([], ["viewer"]),
    )
    with pin_sender_access("admin-uid", "general_viewer"):
        reason = memory_edit_refusal("admin-uid", "org")[1]
    assert reason.startswith("You don't have access to modify memories as a general viewer.")


def test_memory_refusal_without_a_role(monkeypatch):
    from utils.auth.viewer_run import memory_edit_refusal

    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: [])
    assert memory_edit_refusal("uid", "org")[1] == (
        "You don't have access to modify memories because you have no role in this "
        "organization. Ask an admin to assign you one in org Settings."
    )


def test_memory_refusal_without_an_org():
    from utils.auth.viewer_run import memory_edit_refusal

    assert memory_edit_refusal("uid", "")[1] == (
        "Aurora could not determine this person's organization, so memory was not "
        "modified. Try again. If it keeps failing, check that their account belongs "
        "to an organization."
    )


def test_memory_refusal_reports_a_failed_switch_read(monkeypatch):
    from utils.auth.viewer_run import memory_edit_refusal

    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: ["viewer"])
    _memory_switches(monkeypatch, viewer=None)
    # Still fails closed, but is not reported as the switch being off.
    assert memory_edit_refusal("uid", "org") is not None
    assert memory_edit_refusal("uid", "org")[1] == (
        "Aurora could not read the 'Viewers can modify memories' setting, so memory was not "
        "modified. This is a temporary read failure, not a permission change. Try again shortly."
    )


# --- conversation audit ------------------------------------------------------

from utils.auth.viewer_run import may_audit_chats  # noqa: E402


def _roles(monkeypatch, roles):
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda *_a, **_k: roles)


def test_admins_may_audit_whatever_the_setting(monkeypatch):
    _roles(monkeypatch, ["admin"])
    monkeypatch.setattr("utils.auth.viewer_run.org_allows_editor_audit", lambda _org: False)
    assert may_audit_chats("u", "org") is True


def test_editors_may_audit_only_when_the_org_allows(monkeypatch):
    _roles(monkeypatch, ["editor"])
    monkeypatch.setattr("utils.auth.viewer_run.org_allows_editor_audit", lambda _org: False)
    assert may_audit_chats("u", "org") is False
    monkeypatch.setattr("utils.auth.viewer_run.org_allows_editor_audit", lambda _org: True)
    assert may_audit_chats("u", "org") is True


def test_viewers_and_roleless_users_never_audit(monkeypatch):
    monkeypatch.setattr("utils.auth.viewer_run.org_allows_editor_audit", lambda _org: True)
    for roles in (["viewer"], [], None):
        _roles(monkeypatch, roles)
        assert may_audit_chats("u", "org") is False


def test_audit_setting_defaults_to_admins_only(monkeypatch):
    seen = {}

    def _flag(_org, key, default=False):
        seen[key] = default
        return default

    monkeypatch.setattr("utils.auth.viewer_run._org_flag", _flag)
    from utils.auth.viewer_run import org_allows_editor_audit
    assert org_allows_editor_audit("org") is False and seen == {"editor_can_audit_chats": False}


def test_a_slack_guest_never_audits_even_under_an_admin_owner(monkeypatch):
    _roles(monkeypatch, ["admin"])
    monkeypatch.setattr(
        "utils.auth.connector_access.general_viewer_access", lambda _uid: Access([], ["viewer"]),
    )
    with pin_sender_access("admin-uid", "general_viewer"):
        assert may_audit_chats("admin-uid", "org") is False
    assert may_audit_chats("admin-uid", "org") is True


def test_role_lookup_error_or_missing_ids_mean_no(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("casbin down")

    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", boom)
    assert may_audit_chats("u", "org") is False
    assert may_audit_chats("", "org") is False and may_audit_chats("u", "") is False


def test_a_failed_setting_read_keeps_editors_out(monkeypatch):
    _roles(monkeypatch, ["editor"])

    class Pool:
        def get_admin_connection(self):
            raise RuntimeError("db down")

    monkeypatch.setattr("utils.db.connection_pool.db_pool", Pool())
    assert may_audit_chats("u", "org") is False


def test_only_a_real_refusal_is_coded_as_denied(monkeypatch):
    from utils.auth.viewer_run import (
        MEMORY_EDIT_DENIED, MEMORY_ORG_UNKNOWN, MEMORY_SETTING_UNREADABLE,
    )

    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: ["viewer"])
    _memory_switches(monkeypatch, viewer=False)
    assert memory_edit_refusal("uid", "org")[0] == MEMORY_EDIT_DENIED
    _memory_switches(monkeypatch, viewer=None)
    assert memory_edit_refusal("uid", "org")[0] == MEMORY_SETTING_UNREADABLE
    assert memory_edit_refusal("uid", "")[0] == MEMORY_ORG_UNKNOWN
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda _uid, _org: [])
    assert memory_edit_refusal("uid", "org")[0] == MEMORY_EDIT_DENIED



# ---------------------------------------------------------------------------
# may_read_incident_run — the cross-org gate for incident run data.
# incident_thoughts / incident_citations have no row-level security, so an
# endpoint that selects them by incident_id alone leaks them across orgs. The
# gate resolves the incident in the caller's own org first, then applies
# History's rule (may_read_chat) for the incident-linked run.
# ---------------------------------------------------------------------------

class _IncidentsTable:
    """A one-row ``incidents`` table for the gate's lookup. The row exists in
    ``INCIDENT_ORG`` only. A query that filters on org_id returns it only when
    the bound org matches; a query that dropped the org predicate returns it for
    any caller — which must make the cross-org test fail, so the test genuinely
    depends on the tenant boundary rather than on a fixture hard-wired to None.
    """

    INCIDENT_ID = "inc-1"
    INCIDENT_ORG = "org-v"

    def __init__(self, *, raises=False):
        self._raises = raises
        self._result = None
        self.executed = []

    def execute(self, sql, params=None):
        if self._raises:
            raise RuntimeError("db down")
        self.executed.append((sql, params))
        params = tuple(params or ())
        incident_id = params[0] if len(params) >= 1 else None
        match = incident_id == self.INCIDENT_ID
        if "org_id" in sql:  # the gate's predicate is present
            org_id = params[1] if len(params) >= 2 else None
            match = match and org_id == self.INCIDENT_ORG
        self._result = (1,) if match else None

    def fetchone(self):
        return self._result


def test_incident_run_gate_blocks_a_caller_from_another_org(monkeypatch):
    from utils.auth import viewer_run

    called = []
    monkeypatch.setattr(viewer_run, "may_read_chat",
                        lambda *a, **k: called.append(a) or True)
    cur = _IncidentsTable()  # the incident lives in "org-v"
    assert viewer_run.may_read_incident_run(cur, "uid", "other-org", "inc-1") is False
    # The gate must have scoped the lookup to the caller's org, by both the
    # predicate and the bound parameters — not matched on incident_id alone.
    sql, params = cur.executed[-1]
    assert "org_id = %s" in sql
    assert params == ("inc-1", "other-org")
    # History is never consulted once the org check fails.
    assert called == []


def test_incident_run_gate_defers_to_history_for_a_same_org_caller(monkeypatch):
    from utils.auth import viewer_run

    seen = {}

    def _spy(user_id, org_id, owner_id, incident_linked, action_run):
        seen.update(dict(user_id=user_id, org_id=org_id, owner_id=owner_id,
                         incident_linked=incident_linked, action_run=action_run))
        return True

    monkeypatch.setattr(viewer_run, "may_read_chat", _spy)
    cur = _IncidentsTable()
    assert viewer_run.may_read_incident_run(cur, "uid", "org-v", "inc-1") is True
    # Treated as an incident-linked run, exactly as History treats one.
    assert seen == dict(user_id="uid", org_id="org-v", owner_id=None,
                        incident_linked=True, action_run=False)


def test_incident_run_gate_honours_a_history_denial(monkeypatch):
    from utils.auth import viewer_run
    monkeypatch.setattr(viewer_run, "may_read_chat", lambda *a, **k: False)
    cur = _IncidentsTable()  # same-org incident resolves, but History says no
    assert viewer_run.may_read_incident_run(cur, "uid", "org-v", "inc-1") is False


def test_incident_run_gate_fails_closed_on_missing_args(monkeypatch):
    from utils.auth import viewer_run
    monkeypatch.setattr(viewer_run, "may_read_chat", lambda *a, **k: True)
    assert viewer_run.may_read_incident_run(_IncidentsTable(), "", "org-v", "inc-1") is False
    assert viewer_run.may_read_incident_run(_IncidentsTable(), "uid", "", "inc-1") is False
    assert viewer_run.may_read_incident_run(_IncidentsTable(), "uid", "org-v", "") is False


def test_incident_run_gate_does_not_report_a_failed_lookup_as_missing():
    from utils.auth import viewer_run
    with pytest.raises(RuntimeError):
        viewer_run.may_read_incident_run(_IncidentsTable(raises=True), "uid", "org-v", "inc-1")
