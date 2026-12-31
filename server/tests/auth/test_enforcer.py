"""Tests the Casbin RBAC enforcer behind ``@require_permission`` on every
authenticated route. Pins single-role-per-(user, org) replacement (so a
demotion can't leave the old role in place -- silent privilege
escalation) and the per-org domain matcher (so policies scoped to one
org can't leak across tenants).
"""

from unittest.mock import MagicMock

import contextlib

import pytest

from utils.auth import enforcer as enforcer_module
from utils.auth.enforcer import assign_role_to_user


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_enforcer(monkeypatch):
    """Return a MagicMock standing in for ``get_enforcer()``."""
    fake = MagicMock(name="casbin_enforcer")
    fake.get_roles_for_user_in_domain.return_value = []
    monkeypatch.setattr(enforcer_module, "get_enforcer", lambda: fake)
    monkeypatch.setattr(enforcer_module, "get_redis_client", lambda: None)
    monkeypatch.setattr(enforcer_module, "_role_write_lock", lambda *_: contextlib.nullcontext())
    return fake


# ---------------------------------------------------------------------------
# Replace-not-add semantics
# ---------------------------------------------------------------------------


class TestRoleReplacement:
    """Every old role must be removed before the new one is added."""

    def test_editor_to_viewer_removes_editor_then_adds_viewer(self, fake_enforcer):
        """``[editor] -> viewer``: one remove, one add."""
        fake_enforcer.get_roles_for_user_in_domain.return_value = ["editor"]

        assign_role_to_user("u-1", "viewer", "org-7")

        fake_enforcer.remove_grouping_policy.assert_called_once_with(
            "u-1", "editor", "org-7",
        )
        fake_enforcer.add_grouping_policy.assert_called_once_with(
            "u-1", "viewer", "org-7",
        )

    def test_admin_and_editor_to_viewer_removes_both(self, fake_enforcer):
        """``[admin, editor] -> viewer``: every stale role is dropped."""
        fake_enforcer.get_roles_for_user_in_domain.return_value = ["admin", "editor"]

        assign_role_to_user("u-1", "viewer", "org-7")

        removed = {
            call.args[1]
            for call in fake_enforcer.remove_grouping_policy.call_args_list
        }
        assert removed == {"admin", "editor"}
        assert fake_enforcer.remove_grouping_policy.call_count == 2
        fake_enforcer.add_grouping_policy.assert_called_once_with(
            "u-1", "viewer", "org-7",
        )

    def test_viewer_to_viewer_is_idempotent(self, fake_enforcer):
        """Re-assigning the same role: no remove, no re-add."""
        fake_enforcer.get_roles_for_user_in_domain.return_value = ["viewer"]

        assign_role_to_user("u-1", "viewer", "org-7")

        fake_enforcer.remove_grouping_policy.assert_not_called()
        fake_enforcer.add_grouping_policy.assert_not_called()

    def test_no_existing_roles_just_adds_new_role(self, fake_enforcer):
        """Empty role set: nothing to remove, only the new role is added."""
        fake_enforcer.get_roles_for_user_in_domain.return_value = []

        assign_role_to_user("u-1", "editor", "org-7")

        fake_enforcer.remove_grouping_policy.assert_not_called()
        fake_enforcer.add_grouping_policy.assert_called_once_with(
            "u-1", "editor", "org-7",
        )

    def test_promote_drops_other_roles_and_adds_target(self, fake_enforcer):
        """``[viewer, admin] -> editor``: viewer + admin removed, editor added."""
        fake_enforcer.get_roles_for_user_in_domain.return_value = ["viewer", "admin"]

        assign_role_to_user("u-1", "editor", "org-7")

        removed = {
            call.args[1]
            for call in fake_enforcer.remove_grouping_policy.call_args_list
        }
        assert removed == {"viewer", "admin"}
        fake_enforcer.add_grouping_policy.assert_called_once_with(
            "u-1", "editor", "org-7",
        )

    def test_existing_target_role_kept_other_role_removed(self, fake_enforcer):
        """``[viewer, editor] -> editor``: viewer removed, editor not re-added."""
        fake_enforcer.get_roles_for_user_in_domain.return_value = ["viewer", "editor"]

        assign_role_to_user("u-1", "editor", "org-7")

        fake_enforcer.remove_grouping_policy.assert_called_once_with(
            "u-1", "viewer", "org-7",
        )
        fake_enforcer.add_grouping_policy.assert_not_called()

    def test_promote_to_admin_drops_lower_roles_and_adds_admin(self, fake_enforcer):
        """``[viewer, editor] -> admin``: lower roles removed, admin added."""
        fake_enforcer.get_roles_for_user_in_domain.return_value = ["viewer", "editor"]

        assign_role_to_user("u-1", "admin", "org-7")

        removed = {
            call.args[1]
            for call in fake_enforcer.remove_grouping_policy.call_args_list
        }
        assert removed == {"viewer", "editor"}
        assert fake_enforcer.remove_grouping_policy.call_count == 2
        fake_enforcer.add_grouping_policy.assert_called_once_with(
            "u-1", "admin", "org-7",
        )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestPolicyPersistence:
    """Each change is written as it is made; the whole table is never rewritten.

    ``save_policy`` deletes every rule and writes this worker's copy back, so
    two workers assigning roles at once would erase one of them.
    """

    def test_a_role_change_reloads_but_does_not_rewrite_the_policy(self, fake_enforcer):
        fake_enforcer.get_roles_for_user_in_domain.return_value = ["editor"]

        assign_role_to_user("u-1", "viewer", "org-7")

        fake_enforcer.save_policy.assert_not_called()
        fake_enforcer.load_policy.assert_called_once()

    def test_removing_and_revoking_do_not_rewrite_the_policy(self, fake_enforcer):
        fake_enforcer.get_roles_for_user_in_domain.return_value = []

        enforcer_module.remove_role_from_user("u-1", "viewer", "org-7")
        assert enforcer_module.revoke_role_from_user("u-1", "admin", "org-7") == "viewer"

        fake_enforcer.save_policy.assert_not_called()
        fake_enforcer.add_grouping_policy.assert_called_once_with("u-1", "viewer", "org-7")

    def test_a_change_starts_from_the_stored_policy_and_leaves_the_copy_stale(self, fake_enforcer, monkeypatch):
        """Another worker's change may be missing from this copy before and after."""
        monkeypatch.setattr(enforcer_module, "_cached_version", "7")

        assign_role_to_user("u-1", "viewer", "org-7")

        fake_enforcer.load_policy.assert_called_once()
        assert enforcer_module._cached_version is None

    def test_a_write_that_fails_does_not_leave_its_change_in_the_copy(self, fake_enforcer, monkeypatch):
        """Casbin changes its copy before the row is written; a retry must not trust it."""
        monkeypatch.setattr(enforcer_module, "_cached_version", "7")
        fake_enforcer.add_grouping_policy.side_effect = RuntimeError("database down")

        with pytest.raises(RuntimeError):
            assign_role_to_user("u-1", "viewer", "org-7")

        assert enforcer_module._cached_version is None

    def test_one_members_change_at_a_time(self, fake_enforcer, monkeypatch):
        held = []

        @contextlib.contextmanager
        def lock(user_id, org_id):
            held.append((user_id, org_id))
            yield

        monkeypatch.setattr(enforcer_module, "_role_write_lock", lock)
        assign_role_to_user("u-1", "viewer", "org-7")
        enforcer_module.remove_role_from_user("u-2", "viewer", "org-7")
        assert held == [("u-1", "org-7"), ("u-2", "org-7")]

    def test_the_lock_between_workers_takes_no_connection_from_the_request_pool(self, monkeypatch):
        # Callers hold a pooled connection already; a second one each emptied the pool.
        engine = MagicMock(name="engine")
        monkeypatch.setattr(enforcer_module, "_engine", engine)
        pool = MagicMock(name="db_pool")
        monkeypatch.setattr("utils.db.connection_pool.db_pool", pool)
        with enforcer_module._role_write_lock("u-1", "org-7"):
            locked = engine.connect.return_value.__enter__.return_value
            sql, params = locked.exec_driver_sql.call_args.args
            assert "pg_advisory_xact_lock" in sql
            assert params == ("aurora.role:org-7:u-1",)
            locked.rollback.assert_not_called()
            # By now, and committed on a connection of its own, the member's
            # duplicated role rows are gone: the caller loads the policy next.
            cleanup = engine.begin.return_value.__enter__.return_value
            cleanup.exec_driver_sql.assert_called_once_with(
                enforcer_module._DROP_DUPLICATE_ROLES, ("u-1", "org-7"))
            engine.begin.return_value.__exit__.assert_called_once()
        locked.rollback.assert_called_once()
        pool.get_admin_connection.assert_not_called()

    def test_a_forked_worker_starts_without_the_parents_connections(self, monkeypatch):
        # Built before the server forks: a connection opened by then would be one socket in every worker.
        monkeypatch.setattr(enforcer_module, "_enforcer", None)
        monkeypatch.setattr(enforcer_module, "_engine", None)
        fake = MagicMock(name="casbin_enforcer")
        fake.get_policy.return_value = []
        monkeypatch.setattr(enforcer_module.casbin, "Enforcer", MagicMock(return_value=fake))
        monkeypatch.setattr(enforcer_module, "Adapter", MagicMock())
        engine = MagicMock(name="engine")
        monkeypatch.setattr(enforcer_module, "create_engine", MagicMock(return_value=engine))
        hooks = []
        monkeypatch.setattr(enforcer_module.os, "register_at_fork", lambda **hook: hooks.append(hook))

        enforcer_module.get_enforcer()

        (hook,) = hooks
        hook["after_in_child"]()
        engine.dispose.assert_called_once_with(close=False)


# ---------------------------------------------------------------------------
# Domain (org) matcher
# ---------------------------------------------------------------------------


class TestDomainMatch:
    """``_domain_match`` enforces org isolation; ``*`` is the only wildcard."""

    @pytest.fixture
    def domain_match(self, monkeypatch):
        """Run ``get_enforcer`` and return the domain matcher closure it registers."""
        monkeypatch.setattr(enforcer_module, "_enforcer", None)

        fake = MagicMock(name="casbin_enforcer")
        fake.get_policy.return_value = []
        monkeypatch.setattr(
            enforcer_module.casbin,
            "Enforcer",
            MagicMock(return_value=fake),
        )

        enforcer_module.get_enforcer()

        g_calls = [
            call
            for call in fake.add_named_domain_matching_func.call_args_list
            if call.args and call.args[0] == "g"
        ]
        assert g_calls, "domain matcher was never registered for 'g'"
        return g_calls[-1].args[1]

    def test_exact_org_match(self, domain_match):
        assert domain_match("org-x", "org-x") is True

    def test_wildcard_in_policy_matches_any_org(self, domain_match):
        """``key2 == "*"`` -> match. Built-in role policies rely on this."""
        assert domain_match("org-x", "*") is True

    def test_two_concrete_orgs_do_not_match(self, domain_match):
        """``org-x`` must not inherit policies scoped to ``org-y``."""
        assert domain_match("org-x", "org-y") is False

    def test_wildcard_only_matches_when_in_policy_position(self, domain_match):
        """Asymmetric: a request with org=``*`` must NOT match every policy."""
        assert domain_match("*", "org-x") is False

    def test_empty_strings_do_not_match_anything(self, domain_match):
        assert domain_match("", "org-x") is False
        assert domain_match("org-x", "") is False
