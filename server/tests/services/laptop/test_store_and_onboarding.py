"""Tokens are stored hashed, and mapping starts only when a laptop gains reach."""

import pytest

from services.laptop import onboarding, store
from services.laptop.store import Install


def test_a_token_is_never_what_is_stored():
    token = store.new_token()
    assert token.startswith(store.TOKEN_PREFIX)
    assert token not in store.hash_token(token)
    assert len(store.hash_token(token)) == 64
    assert store.new_token() != token


def test_a_token_of_the_wrong_shape_never_reaches_the_database(monkeypatch):
    def boom():
        raise AssertionError("the database was asked")
    monkeypatch.setattr(store.db_pool, "get_admin_connection", boom, raising=False)
    assert store.resolve_token("") is None
    assert store.resolve_token("aurora_mcp_abc") is None
    assert store.resolve_token(store.TOKEN_PREFIX + "x" * 200) is None


def _inventory(*pairs):
    tools = {}
    for program, name in pairs:
        tools.setdefault(program, []).append({"name": name, "in_scope": True})
    return {"tools": [{"id": p, "runnable": True, "accounts": a} for p, a in tools.items()]}


def test_reach_is_programs_and_what_each_has_in_scope():
    inventory = _inventory(("aws", "work"), ("kubectl", "prod"))
    inventory["tools"].append({"id": "pagerduty", "runnable": False, "accounts": []})
    inventory["tools"][0]["accounts"].append({"name": "personal", "in_scope": False})
    assert onboarding.reach(inventory) == {("aws", "work"), ("kubectl", "prod")}
    assert onboarding.reach({}) == set()
    assert onboarding.reach({"tools": "nonsense"}) == set()


def test_the_same_inventory_again_starts_nothing(monkeypatch):
    install = Install(id="l", org_id="o", user_id="u")
    same = _inventory(("aws", "work"))
    monkeypatch.setattr(onboarding, "get_redis_client", lambda: (_ for _ in ()).throw(AssertionError("not needed")))
    assert onboarding.after_inventory(install, same, same) is False


def _mapping(monkeypatch, online):
    """Stand-ins for the task queue, Redis and whether a laptop is connected."""
    import sys
    import types

    from tests.services.laptop.fakes import FakeRedis

    scheduled = []
    task = types.SimpleNamespace(apply_async=lambda **kwargs: scheduled.append(kwargs))
    monkeypatch.setitem(sys.modules, "chat.background.prediscovery_task",
                        types.SimpleNamespace(run_prediscovery=task))
    redis = FakeRedis()
    monkeypatch.setattr(onboarding, "get_redis_client", lambda: redis)
    state = {"online": online}
    monkeypatch.setattr(onboarding.routing, "any_online", lambda user_id, org_id: state["online"])
    return scheduled, redis, state


def test_new_reach_with_no_laptop_connected_waits_for_its_first_poll(monkeypatch):
    # Setup reports the inventory before a coding-agent session has started the
    # laptop. A mapping started then reads nothing and writes "nothing found".
    scheduled, _redis, _state = _mapping(monkeypatch, online=False)
    install = Install(id="l", org_id="o", user_id="u")

    assert onboarding.after_inventory(install, {}, _inventory(("aws", "work"))) is False
    assert scheduled == []

    assert onboarding.on_connected(install) is True
    assert len(scheduled) == 1
    assert scheduled[0]["kwargs"] == {"user_id": "u", "trigger": "new_connector"}

    # It was asked for once, so it starts once.
    assert onboarding.on_connected(install) is False
    assert len(scheduled) == 1


def test_new_reach_with_a_laptop_connected_starts_one_mapping_and_a_second_report_does_not(monkeypatch):
    scheduled, redis, _state = _mapping(monkeypatch, online=True)
    install = Install(id="l", org_id="o", user_id="u")

    assert onboarding.after_inventory(install, {}, _inventory(("aws", "work"))) is True
    assert onboarding.after_inventory(install, {}, _inventory(("aws", "work"), ("gh", "github.com"))) is False
    assert len(scheduled) == 1
    assert scheduled[0]["kwargs"] == {"user_id": "u", "trigger": "new_connector"}
    # The second one was held back by the debounce, not dropped: it is still
    # asked for, and the next laptop to connect tries again.
    assert redis.exists(onboarding._wanted("o"))


def test_a_laptop_connecting_with_nothing_asked_for_starts_nothing(monkeypatch):
    scheduled, _redis, _state = _mapping(monkeypatch, online=True)
    assert onboarding.on_connected(Install(id="l", org_id="o", user_id="u")) is False
    assert scheduled == []


def test_asking_for_a_mapping_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("redis is down")
    monkeypatch.setattr(onboarding, "get_redis_client", boom)
    install = Install(id="l", org_id="o", user_id="u")
    assert onboarding.want_mapping("u", "o") is False
    assert onboarding.on_connected(install) is False


# ---- a person who leaves an org takes their laptops with them ----


class _RevokeCursor:
    def __init__(self, hashes):
        self.hashes = hashes
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((" ".join(sql.split()), params))

    def fetchall(self):
        return [(h,) for h in self.hashes]


def test_every_laptop_of_a_person_who_leaves_is_revoked_and_forgotten(monkeypatch):
    monkeypatch.setattr(store, "_resolve_cache", {"hash-1": (0.0, "cached"), "other": (0.0, "kept")})
    cursor = _RevokeCursor(["hash-1", "hash-2"])
    assert store.revoke_user_installs(cursor, "org-1", "user-1") == 2
    sql, params = cursor.executed[0]
    assert "SET status = 'revoked'" in sql
    assert "org_id = %s AND user_id = %s AND status = 'active'" in sql
    assert params == ("org-1", "user-1")
    # A token already resolved in this process stops working at once, not when the cache expires.
    assert store._resolve_cache == {"other": (0.0, "kept")}


def test_a_person_with_no_laptop_revokes_nothing():
    assert store.revoke_user_installs(_RevokeCursor([]), "org-1", "user-1") == 0


@pytest.fixture
def demotion(monkeypatch):
    """revoke_if_demoted with the permission engine and the database replaced."""
    import contextlib
    import sys
    import types

    state = {"may_connect": False, "asked": [], "revoked": [], "fail": None}

    def enforce(user_id, org_id, resource, action):
        state["asked"].append((user_id, org_id, resource, action))
        if state["fail"]:
            raise state["fail"]
        return state["may_connect"]

    @contextlib.contextmanager
    def org_cursor(user_id, org_id):
        yield "cursor-for-%s" % org_id

    def revoke(cursor, org_id, user_id):
        state["revoked"].append((cursor, org_id, user_id))
        return 2

    monkeypatch.setitem(sys.modules, "utils.auth.enforcer", types.SimpleNamespace(enforce_with_reload=enforce))
    monkeypatch.setattr(store, "org_cursor", org_cursor)
    monkeypatch.setattr(store, "revoke_user_installs", revoke)
    return state


def test_a_member_whose_role_can_no_longer_connect_a_laptop_loses_theirs(demotion):
    assert store.revoke_if_demoted("user-1", "org-1") == 2
    # The question asked is the one connecting a laptop asks.
    assert demotion["asked"] == [("user-1", "org-1", "connectors", "write")]
    assert demotion["revoked"] == [("cursor-for-org-1", "org-1", "user-1")]


def test_a_member_who_can_still_connect_a_laptop_keeps_theirs(demotion):
    demotion["may_connect"] = True
    assert store.revoke_if_demoted("user-1", "org-1") == 0
    assert demotion["revoked"] == []


def test_when_the_permission_cannot_be_read_nothing_is_revoked_and_nothing_is_raised(demotion):
    demotion["fail"] = RuntimeError("policy store is away")
    assert store.revoke_if_demoted("user-1", "org-1") == 0
    assert demotion["revoked"] == []


@pytest.mark.parametrize("user_id,org_id", [("", "org-1"), ("user-1", ""), ("user-1", None)])
def test_with_no_member_or_no_org_nothing_is_asked(demotion, user_id, org_id):
    assert store.revoke_if_demoted(user_id, org_id) == 0
    assert demotion["asked"] == []


def _body_of(path, function):
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3] / path).read_text()
    node = next(n for n in ast.walk(ast.parse(source))
                if isinstance(n, ast.FunctionDef) and n.name == function)
    return ast.get_source_segment(source, node)


def test_both_ways_of_removing_a_member_revoke_their_laptops_before_the_user_goes():
    for path, function in (("services/member_removal.py", "remove_org_member"),
                           ("routes/admin_routes.py", "delete_user")):
        body = _body_of(path, function)
        assert "laptop_store.revoke_user_installs(" in body, "%s:%s" % (path, function)
        # While the user row is still there, in the same transaction.
        assert body.index("laptop_store.revoke_user_installs(") < body.index("DELETE FROM users"), function


def test_every_way_of_changing_a_role_checks_the_members_laptops_after_the_new_role_is_in_force():
    for path, function, in_force in (
        ("routes/admin_routes.py", "assign_role", "assign_role_to_user("),
        ("routes/admin_routes.py", "revoke_role", "revoke_role_from_user("),
        ("routes/org_routes.py", "add_member", "assign_role_to_user("),
    ):
        body = _body_of(path, function)
        assert "laptop_store.revoke_if_demoted(" in body, "%s:%s" % (path, function)
        assert body.index(in_force) < body.index("laptop_store.revoke_if_demoted("), function
