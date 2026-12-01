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


def test_new_reach_starts_one_mapping_and_a_second_report_does_not(monkeypatch):
    import sys
    import types

    scheduled = []
    task = types.SimpleNamespace(apply_async=lambda **kwargs: scheduled.append(kwargs))
    monkeypatch.setitem(sys.modules, "chat.background.prediscovery_task",
                        types.SimpleNamespace(run_prediscovery=task))

    class Redis:
        def __init__(self):
            self.keys = set()
        def set(self, key, value, nx=False, ex=None):
            if nx and key in self.keys:
                return None
            self.keys.add(key)
            return True

    redis = Redis()
    monkeypatch.setattr(onboarding, "get_redis_client", lambda: redis)
    install = Install(id="l", org_id="o", user_id="u")

    assert onboarding.after_inventory(install, {}, _inventory(("aws", "work"))) is True
    assert onboarding.after_inventory(install, {}, _inventory(("aws", "work"), ("gh", "github.com"))) is False
    assert len(scheduled) == 1
    assert scheduled[0]["kwargs"] == {"user_id": "u", "trigger": "new_connector"}
