"""Tokens are stored hashed, and mapping starts only when a laptop gains reach."""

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
