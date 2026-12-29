"""Instances are stored, listed and read per grant, and no secret leaves the server."""

import contextlib
import json

import pytest

from connectors.redis_connector import client, instances

USER = "11111111-2222-3333-4444-555555555555"


def _record(host="prod.cache.example.com", name="prod", **over):
    return instances._normalize({
        "host": host, "port": 6379, "name": name, "tls": True, "username": "aurora", "password": "s3cret-pw",
        "version": "7.2.4", "engine": "Redis", "mode": "standalone", "login_access": client.LOGIN_READ_ONLY,
        "validated_at": "2026-12-28T00:00:00+00:00", **over,
    })


@pytest.fixture
def routes(monkeypatch):
    pytest.importorskip("flask")
    from routes.redis import redis_routes as module

    monkeypatch.setattr(module, "clear_credentials_cache", lambda user_id: None)
    monkeypatch.setattr(instances, "instances_lock", lambda user_id: contextlib.nullcontext())
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: True)
    # The Access rules table: which scopes have rules, what was forgotten, whether it was committed.
    module.access = {"rules": set(), "forgotten": [], "committed": False, "admin": True}

    class _Connection:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        cursor = __enter__

        def commit(self):
            module.access["committed"] = True

        def execute(self, sql, params=()):
            # The only statement the route runs itself: every Redis rule of the organization goes.
            assert sql.startswith("DELETE FROM org_connector_access")
            assert params == ("org-1", "redis")
            self.rowcount = len(module.access["rules"])
            module.access["forgotten"] += sorted(module.access["rules"])

    def forget(cur, org_id, connector, scope_ids, user_id):
        hit = module.access["rules"] & set(scope_ids)
        module.access["forgotten"] += sorted(hit)
        return len(hit)

    monkeypatch.setattr(module, "db_pool", type("Pool", (), {"get_connection": lambda self: _Connection()})())
    monkeypatch.setattr(module, "set_rls_context", lambda cur, conn, user_id, log_prefix="": "org-1")
    monkeypatch.setattr(module, "forget_scopes", forget)
    monkeypatch.setattr(module, "enforce_with_reload", lambda user_id, org_id, obj, act: module.access["admin"])
    return module


@pytest.fixture
def stored(monkeypatch):
    """The org's list, held in memory. Returns it so a test can seed and read it."""
    state = {"records": [], "deleted": False}

    def store(user_id, records):
        state["records"] = [instances._normalize(r) for r in records]

    monkeypatch.setattr(instances, "list_instances", lambda user_id, raise_on_error=False: list(state["records"]))
    monkeypatch.setattr(instances, "store_instances", store)
    monkeypatch.setattr(instances, "sync_connections", lambda user_id, records: None)
    return state


def _call(fn, path, method="GET", **request):
    import flask

    with flask.Flask(__name__).test_request_context(path, method=method, **request):
        result = fn.__wrapped__(USER)
    if isinstance(result, tuple):
        return result[0].get_json(), result[1]
    return result.get_json(), result.status_code


def _probe(access=client.LOGIN_READ_ONLY):
    return lambda target: {"version": "7.2.4", "engine": "Redis", "mode": "standalone", "role": "primary", "login_access": access}


# --- storage ----------------------------------------------------------------------------------


def test_a_summary_has_no_password_and_no_client_secret():
    record = _record(auth=client.AUTH_ENTRA, tenant_id="t", client_id="app", client_secret="s3cret-app")
    shown = json.dumps(instances.summary(record))
    assert "s3cret" not in shown
    assert '"clientId": "app"' in shown
    assert instances.summary(record)["accountId"] == "prod.cache.example.com:6379"


def test_one_instance_needs_no_name_and_several_need_one(monkeypatch):
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: True)
    prod, staging = _record(), _record("staging.cache.example.com", "staging")
    assert instances.resolve(USER, [prod], None) is prod
    assert instances.resolve(USER, [prod, staging], "STAGING") is staging
    assert instances.resolve(USER, [prod, staging], "prod.cache.example.com:6379") is prod
    with pytest.raises(instances.InstanceAccessError) as refused:
        instances.resolve(USER, [prod, staging], None)
    assert refused.value.code == "INSTANCE_REQUIRED"
    assert "prod, staging" in refused.value.message


def test_an_instance_the_team_was_not_granted_is_refused_and_not_named(monkeypatch):
    prod, staging = _record(), _record("staging.cache.example.com", "staging")
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: account_id.startswith("staging"))
    monkeypatch.setattr(instances, "denial", lambda user_id: "denied")
    with pytest.raises(instances.InstanceAccessError) as refused:
        instances.resolve(USER, [prod, staging], "prod")
    assert refused.value.code == "CONNECTOR_DENIED"
    with pytest.raises(instances.InstanceAccessError) as unknown:
        instances.resolve(USER, [prod, staging], "nope")
    assert "Yours: staging" in unknown.value.message
    assert "prod" not in unknown.value.message
    assert instances.resolve(USER, [prod, staging], None) is staging


def test_a_failed_access_lookup_does_not_open_an_instance(monkeypatch):
    import utils.auth.connector_access as access

    def broken(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(access, "may_use", broken)
    assert instances.allowed(USER, "prod.cache.example.com:6379") is False


# --- connect ----------------------------------------------------------------------------------


def test_connect_checks_the_login_and_stores_what_it_found(monkeypatch, routes, stored):
    monkeypatch.setattr(client, "probe", _probe(client.LOGIN_CAN_WRITE))
    body, status = _call(routes.connect, "/redis/connect", "POST", json={
        "host": "Prod.Cache.Example.com", "port": 6380, "name": "prod", "username": "aurora", "password": " s3cret-pw ",
    })
    assert status == 200
    assert body["accountId"] == "prod.cache.example.com:6380"
    assert body["replaced"] is False
    assert body["instances"][0]["loginAccess"] == client.LOGIN_CAN_WRITE
    assert body["instances"][0]["version"] == "7.2.4"
    assert "s3cret" not in json.dumps(body)
    # Spaces can be part of a password: it is stored as typed.
    assert stored["records"][0]["password"] == " s3cret-pw "
    assert stored["records"][0]["tls"] is True


def test_connecting_the_same_endpoint_again_replaces_its_login_and_keeps_its_name(monkeypatch, routes, stored):
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging")]
    monkeypatch.setattr(client, "probe", _probe())
    body, status = _call(routes.connect, "/redis/connect", "POST", json={
        "host": "prod.cache.example.com", "port": 6379, "username": "aurora", "password": "new-pw",
    })
    assert status == 200
    assert body["replaced"] is True
    assert [(r["name"], r["password"]) for r in stored["records"]] == [("prod", "new-pw"), ("staging", "s3cret-pw")]


@pytest.mark.parametrize("field, value", [
    ("password", "pw\r\nflush_all"), ("password", "pw\nx"), ("username", "a\nb"), ("clientSecret", "s\r\nx"),
])
def test_a_login_with_a_line_break_is_refused_by_the_form(routes, stored, monkeypatch, field, value):
    monkeypatch.setattr(client, "probe", lambda target: pytest.fail("nothing may be sent"))
    form = {"host": "h.example.com", "port": 6379, "username": "aurora", "password": "pw"}
    if field == "clientSecret":
        form = {"host": "h.example.com", "auth": "entra", "tenantId": "t.example.com", "clientId": "c"}
    body, status = _call(routes.connect, "/redis/connect", "POST", json={**form, field: value})
    assert status == 400
    assert "line break" in body["error"]


@pytest.mark.parametrize("port", [0, "0", 70000, "abc", -1])
def test_a_port_out_of_range_is_refused_not_replaced(routes, stored, port):
    body, status = _call(routes.connect, "/redis/connect", "POST", json={"host": "h.example.com", "port": port})
    assert status == 400
    assert "Port must be between 1 and 65535" in body["error"]


def test_an_emptied_name_removes_the_name(monkeypatch, routes, stored):
    stored["records"] = [_record()]
    monkeypatch.setattr(client, "probe", _probe())
    body, status = _call(routes.connect, "/redis/connect", "POST", json={
        "host": "prod.cache.example.com", "port": 6379, "name": "", "username": "aurora", "password": "new-pw",
    })
    assert status == 200
    assert body["replaced"] is True
    assert stored["records"][0]["name"] is None


def test_a_login_redis_refuses_is_not_stored_and_the_reason_is_shown(monkeypatch, routes, stored):
    def refuse(target):
        raise client.RedisError("auth", "Redis rejected the user name or password")

    monkeypatch.setattr(client, "probe", refuse)
    body, status = _call(routes.connect, "/redis/connect", "POST", json={"host": "h.example.com", "password": "x"})
    assert status == 400
    assert body["error"] == "Redis rejected the user name or password"
    assert stored["records"] == []


@pytest.mark.parametrize("payload, expected", [
    ({"host": "redis://h.example.com"}, "Host"),
    ({"host": "h.example.com:6379"}, "Host"),
    ({"host": "h.example.com", "port": 70000}, "Port"),
    ({"host": "h.example.com", "port": "abc"}, "Port"),
    ({"host": "h.example.com", "username": "aurora"}, "Password is required"),
    ({"host": "h.example.com", "auth": "entra", "tenantId": "a/b", "clientId": "c", "clientSecret": "s"}, "Tenant ID"),
    ({"host": "h.example.com", "auth": "entra", "tenantId": "t", "clientId": "", "clientSecret": "s"}, "Client ID"),
    ({"host": "h.example.com", "auth": "entra", "tenantId": "t", "clientId": "c", "clientSecret": "s", "tls": False}, "needs TLS"),
    ({"host": "h.example.com", "name": "x" * 101}, "Name"),
])
def test_bad_details_are_refused_before_the_instance_is_contacted(monkeypatch, routes, stored, payload, expected):
    monkeypatch.setattr(client, "probe", lambda target: pytest.fail("the instance must not be contacted"))
    body, status = _call(routes.connect, "/redis/connect", "POST", json=payload)
    assert status == 400
    assert expected in body["error"]


def test_a_second_instance_cannot_take_the_name_of_the_first(monkeypatch, routes, stored):
    stored["records"] = [_record()]
    monkeypatch.setattr(client, "probe", lambda target: pytest.fail("the instance must not be contacted"))
    body, status = _call(routes.connect, "/redis/connect", "POST", json={"host": "other.example.com", "name": "PROD"})
    assert status == 409


def test_an_instance_the_caller_was_not_granted_cannot_be_overwritten_or_probed(monkeypatch, routes, stored):
    stored["records"] = [_record()]
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: False)
    monkeypatch.setattr(client, "probe", lambda target: pytest.fail("the instance must not be contacted"))
    body, status = _call(routes.connect, "/redis/connect", "POST", json={
        "host": "prod.cache.example.com", "username": "x", "password": "guess",
    })
    assert status == 403
    assert body["code"] == "CONNECTOR_DENIED"
    assert stored["records"][0]["password"] == "s3cret-pw"


def test_a_vault_error_is_never_taken_for_an_empty_list(monkeypatch, routes, stored):
    def broken(user_id, raise_on_error=False):
        raise RuntimeError("vault down")

    monkeypatch.setattr(instances, "list_instances", broken)
    monkeypatch.setattr(client, "probe", _probe())
    _body, status = _call(routes.connect, "/redis/connect", "POST", json={"host": "h.example.com"})
    assert status == 500


# --- status and disconnect --------------------------------------------------------------------


def test_status_checks_each_granted_instance_and_hides_where_the_others_are(monkeypatch, routes, stored):
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging"), _record("secret.internal", None)]
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: not account_id.startswith("secret"))
    pinged = []

    def ping(target, timeout):
        pinged.append(target.host)
        if target.host.startswith("staging"):
            raise client.RedisError("network", "Could not reach staging")

    monkeypatch.setattr(client, "ping", ping)
    body, status = _call(routes.status, "/redis/status")
    assert status == 200
    assert body["connected"] is True
    assert body["aclRules"] == client.ACL_RULES
    prod, staging, hidden = body["instances"]
    assert prod["valid"] is True
    assert staging["valid"] is False
    assert staging["error"] == "Could not reach staging"
    assert hidden == {"accountId": "not-granted-2", "displayName": "An instance your team was not granted", "allowed": False}
    assert sorted(pinged) == ["prod.cache.example.com", "staging.cache.example.com"]
    assert "secret.internal" not in json.dumps(body)
    assert "s3cret" not in json.dumps(body)


def test_removing_one_instance_keeps_the_others(routes, stored):
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging")]
    body, status = _call(routes.disconnect, "/redis/disconnect?account=staging", "DELETE")
    assert status == 200
    assert [i["name"] for i in body["instances"]] == ["prod"]
    assert [r["name"] for r in stored["records"]] == ["prod"]


def test_removing_an_instance_removes_its_access_rules_once_the_list_is_saved(routes, stored):
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging")]
    routes.access["rules"] = {"staging.cache.example.com:6379", "prod.cache.example.com:6379"}
    _body, status = _call(routes.disconnect, "/redis/disconnect?account=staging", "DELETE")
    assert status == 200
    assert routes.access["forgotten"] == ["staging.cache.example.com:6379"]
    assert routes.access["committed"] is True


def test_only_an_admin_removes_an_instance_that_has_access_rules(routes, stored):
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging")]
    routes.access.update(rules={"staging.cache.example.com:6379"}, admin=False)
    body, status = _call(routes.disconnect, "/redis/disconnect?account=staging", "DELETE")
    assert status == 403
    assert "only an admin" in body["error"]
    assert len(stored["records"]) == 2
    assert routes.access["committed"] is False
    # One with no rules is still an editor's to remove.
    _body, status = _call(routes.disconnect, "/redis/disconnect?account=prod", "DELETE")
    assert status == 200
    assert [r["name"] for r in stored["records"]] == ["staging"]


def test_removing_the_last_instance_deletes_the_secret(monkeypatch, routes, stored):
    stored["records"] = [_record()]
    deleted = []
    monkeypatch.setattr(routes, "delete_user_secret", lambda user_id, provider: (deleted.append(provider), (True, 1))[1])
    body, status = _call(routes.disconnect, "/redis/disconnect", "DELETE")
    assert status == 200
    assert body["connected"] is False
    assert deleted == ["redis"]


def test_disconnect_all_leaves_what_the_caller_was_not_granted(monkeypatch, routes, stored):
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging")]
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: account_id.startswith("staging"))
    _body, status = _call(routes.disconnect, "/redis/disconnect", "DELETE")
    assert status == 200
    assert [r["name"] for r in stored["records"]] == ["prod"]
    _body, status = _call(routes.disconnect, "/redis/disconnect?account=prod", "DELETE")
    assert status == 403
    _body, status = _call(routes.disconnect, "/redis/disconnect?account=", "DELETE")
    assert status == 400


# --- the agent's tools ------------------------------------------------------------------------


@pytest.fixture
def tool(monkeypatch, stored):
    from chat.backend.agent.tools import redis_tool

    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: True)
    return redis_tool


def test_the_tools_say_which_instance_a_result_came_from(monkeypatch, tool, stored):
    stored["records"] = [_record()]
    asked = []

    def read(target, operation, *, node=None, **arguments):
        asked.append((target.host, target.password, operation, node, arguments))
        return {"entries": []}

    monkeypatch.setattr(client, "read", read)
    body = json.loads(tool.redis_slowlog(count="7", user_id=USER))
    assert list(body)[:2] == ["instance", "id"]
    assert body["instance"] == "prod"
    assert asked == [("prod.cache.example.com", "s3cret-pw", "slowlog", None, {"count": 7})]
    tool.redis_scan_keys(instance="prod", node="n:1", pattern="a*", limit="x", db=-4, user_id=USER)
    assert asked[1][2:] == ("scan_keys", "n:1", {"pattern": "a*", "limit": 20, "db": 0, "cursor": "0"})


def test_with_several_instances_the_tool_asks_which_one_and_contacts_none(monkeypatch, tool, stored):
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging")]
    monkeypatch.setattr(client, "read", lambda *a, **k: pytest.fail("no instance should be contacted"))
    body = json.loads(tool.redis_overview(user_id=USER))
    assert body["code"] == "INSTANCE_REQUIRED"
    assert "prod, staging" in body["error"]


def test_a_failure_reaches_the_agent_as_a_message_and_a_code(monkeypatch, tool, stored):
    stored["records"] = [_record()]

    def fail(target, operation, **kwargs):
        raise client.RedisError("permission", "This login is not allowed to run CLIENT LIST.")

    monkeypatch.setattr(client, "read", fail)
    body = json.loads(tool.redis_clients(user_id=USER))
    assert body == {"instance": "prod", "id": "prod.cache.example.com:6379", "code": "PERMISSION",
                    "error": "This login is not allowed to run CLIENT LIST."}


def test_listing_instances_shows_no_login_and_only_what_the_user_may_read(monkeypatch, tool, stored):
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging", login_access=client.LOGIN_CAN_WRITE)]
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: account_id.startswith("staging"))
    out = tool.redis_list_instances(user_id=USER)
    body = json.loads(out)
    assert body["count"] == 1
    assert body["instances"][0]["instance"] == "staging"
    assert "only sends read commands" in body["instances"][0]["login"]
    assert "s3cret" not in out
    assert "aurora" not in out
    assert "prod" not in out
    assert tool.is_redis_connected(USER) is True


@pytest.mark.parametrize("name", ["k" * 100, '"' * 200, "é" * 200], ids=["plain", "quotes", "accents"])
def test_an_oversized_result_is_cut_and_still_names_its_instance(tool, name):
    # Quotes and non-ASCII letters grow when the preview is escaped a second time.
    out = tool._dump({"instance": "prod", "id": "h:1", "keys": [name] * 2000})
    body = json.loads(out)
    assert len(out) <= tool.MAX_OUTPUT_CHARS
    assert body["truncated"] is True
    assert body["instance"] == "prod"


def test_a_cut_scan_result_still_says_where_to_go_on(tool):
    out = tool._dump({"instance": "prod", "id": "h:1", "keys": ["é" * 200] * 2000, "complete": False, "next_cursor": "4200"})
    body = json.loads(out)
    assert body["truncated"] is True
    assert body["next_cursor"] == "4200"
    assert body["complete"] is False


def test_a_cut_result_keeps_its_note_its_counts_and_the_node_it_came_from(tool):
    scan = {
        "instance": "prod", "id": "h:1", "keys": [{"key": "é" * 200}] * 100, "keys_not_shown": 130,
        "note": "A sample, not every matching key.", "not_available": {"MEMORY USAGE": "This login is not allowed"},
        "cluster_node": {"address": "10.0.0.7:6379", "role": "replica"},
    }
    body = json.loads(tool._dump(scan))
    assert body["truncated"] is True
    assert {key: body[key] for key in scan if key != "keys"} == {key: scan[key] for key in scan if key != "keys"}
    assert "keys" not in body


def test_every_tool_is_registered_as_read_only_and_named_in_the_skill():
    from pathlib import Path

    from chat.backend.agent.orchestrator.select_skills import _TOOL_METADATA as TOOL_METADATA

    names = ["redis_list_instances", "redis_overview", "redis_slowlog", "redis_clients", "redis_scan_keys"]
    for name in names:
        assert TOOL_METADATA[name]["mutates"] is False
        assert TOOL_METADATA[name]["read_only"] is True
    skill = (Path(__file__).parents[3] / "chat/backend/agent/skills/integrations/redis/SKILL.md").read_text()
    assert all(f"  - {name}\n" in skill for name in names)


# --- the list belongs to the org ---------------------------------------------------------------


def test_the_only_instance_is_still_its_own_scope_and_shows_its_name(monkeypatch):
    # An empty scope would match every instance, including one added later.
    from routes import connector_access

    record = {"account_id": "orders.internal:6379", "name": "orders"}
    monkeypatch.setattr(instances, "list_instances", lambda user_id: [record])
    scopes = connector_access._redis_scopes("u1")
    assert [(s["id"], s["label"]) for s in scopes] == [("orders.internal:6379", "orders")]


def test_the_list_is_stored_under_the_org_whoever_saves_it(monkeypatch):
    from utils.auth import token_management
    from utils.db import org_scope

    saved = []
    record = {"host": "orders.internal", "port": 6379, "password": "p"}
    monkeypatch.setattr(org_scope, "resolve_org", lambda user_id: "org-1")
    monkeypatch.setattr(token_management, "store_tokens_in_db", lambda *a, **k: saved.append(k))
    monkeypatch.setattr(instances, "sync_connections", lambda *a: None)
    instances.store_instances("admin-a", [record])
    instances.store_instances("admin-b", [record])
    assert {k["secret_name"] for k in saved} == {"aurora-dev-org-org-1-redis-token"}
    assert {k["org_id"] for k in saved} == {"org-1"}
    monkeypatch.setattr(org_scope, "resolve_org", lambda user_id: None)
    with pytest.raises(RuntimeError):
        instances.store_instances("u1", [record])


def test_a_leaver_hands_the_instances_to_a_member_who_stays():
    from routes import org_routes

    assert "redis" in org_routes._ORG_OWNED_PROVIDERS


def test_a_pull_request_review_gets_no_redis_tools():
    # Read as text: importing the module needs every provider's SDK.
    from pathlib import Path

    source = (Path(__file__).parents[3] / "chat/backend/agent/tools/cloud_tools.py").read_text()
    assert 'redis_connected and _open("redis") and not is_pr_review' in source


def test_a_name_cannot_be_the_id_of_another_instance():
    records = [instances._normalize({"host": "b.internal", "port": 6379, "name": "b"})]
    assert instances.name_taken(records, "B.internal:6379", "a.internal:6379") is True
    assert instances.name_taken(records, "b.internal:6379", "b.internal:6379") is False
    assert instances.name_taken(records, "orders", "a.internal:6379") is False
    # Nor may a new instance's id be the name another already has.
    named_like_an_id = [instances._normalize({"host": "a.internal", "port": 6379, "name": "c.internal:6379"})]
    assert instances.name_taken(named_like_an_id, None, "c.internal:6379") is True
    assert instances.name_taken(named_like_an_id, None, "d.internal:6379") is False


def test_the_list_is_always_read_from_vault_and_never_from_the_cache(monkeypatch):
    from utils.auth import token_management

    asked = []
    monkeypatch.setattr(token_management, "get_token_data", lambda *a, **k: asked.append(k) or {"instances": []})
    instances.list_instances("u1")
    instances.list_instances("u1", raise_on_error=True)
    assert [k["fresh"] for k in asked] == [True, True]
    assert [k["raise_on_error"] for k in asked] == [False, True]


def test_a_removal_that_stopped_half_way_is_finished_by_asking_again(routes, stored):
    # The list was saved without the instance; its Access rules were not removed.
    stored["records"] = [_record()]
    routes.access["rules"] = {"staging.cache.example.com:6379"}
    body, status = _call(routes.disconnect, "/redis/disconnect?account=Staging.cache.example.com:6379", "DELETE")
    assert status == 200
    assert routes.access["forgotten"] == ["staging.cache.example.com:6379"]
    assert [i["name"] for i in body["instances"]] == ["prod"]
    # A name that is not in the list names no rules: refused, not answered as done.
    body, status = _call(routes.disconnect, "/redis/disconnect?account=staging", "DELETE")
    assert status == 404
    assert routes.access["forgotten"] == ["staging.cache.example.com:6379"]


def test_removing_the_last_instance_removes_every_rule_and_leaves_no_marker(monkeypatch, routes, stored):
    # forget_scopes would leave a "limited" marker, which closes the next instance added to everyone.
    monkeypatch.setattr(routes, "delete_user_secret", lambda user_id, provider: (True, 1))
    monkeypatch.setattr(routes, "forget_scopes", lambda *a, **k: pytest.fail("leaves a marker behind"))
    stored["records"] = [_record()]
    routes.access["rules"] = {"", "prod.cache.example.com:6379"}
    _body, status = _call(routes.disconnect, "/redis/disconnect?account=prod", "DELETE")
    assert status == 200
    assert routes.access["forgotten"] == ["", "prod.cache.example.com:6379"]
    assert routes.access["committed"] is True


def test_the_connections_list_leaves_out_instances_the_caller_was_not_granted(monkeypatch):
    pytest.importorskip("flask")
    from connectors.sqlserver_connector import databases
    from routes import user_connections

    rows = [
        {"provider": "redis", "account_id": "orders.internal:6379"},
        {"provider": "redis", "account_id": "open.internal:6379"},
        {"provider": "aws", "account_id": "123"},
    ]
    monkeypatch.setattr(user_connections, "list_active_connections", lambda user_id: rows)
    monkeypatch.setattr(databases, "allowed", lambda user_id, account_id: False)
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: account_id.startswith("open"))
    assert [c["account_id"] for c in user_connections.get_user_connections_from_db("u1")] == ["open.internal:6379", "123"]


def test_the_generic_disconnect_route_does_not_remove_redis():
    pytest.importorskip("flask")
    from routes.account_management import OWN_DISCONNECT_ONLY

    assert "redis" in OWN_DISCONNECT_ONLY


def test_status_answers_in_time_when_instances_do_not(monkeypatch, routes, stored):
    import threading

    release = threading.Event()
    stored["records"] = [_record(), _record("staging.cache.example.com", "staging")]

    def ping(target, timeout):
        if target.host.startswith("staging"):
            release.wait(5)

    monkeypatch.setattr(client, "ping", ping)
    monkeypatch.setattr(routes, "_STATUS_BUDGET_SECONDS", 0.3)
    body, status = _call(routes.status, "/redis/status")
    release.set()
    assert status == 200
    assert {i["name"]: i["valid"] for i in body["instances"]} == {"prod": True, "staging": None}



def test_a_list_that_cannot_be_loaded_is_not_reported_as_nothing_connected(monkeypatch, routes, tool):
    def sealed(user_id, raise_on_error=False):
        if raise_on_error:
            raise RuntimeError("Vault is sealed")
        return []

    monkeypatch.setattr(instances, "list_instances", sealed)
    _body, status = _call(routes.status, "/redis/status")
    assert status == 500
    for answer in (tool.redis_overview(user_id=USER), tool.redis_list_instances(user_id=USER)):
        assert json.loads(answer)["code"] == "ERROR"
        assert "still connected" in json.loads(answer)["error"]


def test_a_very_long_list_of_instances_is_cut_and_says_so(monkeypatch, tool, stored):
    stored["records"] = [instances._normalize({"host": f"h{n}.internal", "port": 6379}) for n in range(60)]
    monkeypatch.setattr(instances, "allowed", lambda user_id, account_id: True)
    body = json.loads(tool.redis_list_instances(user_id=USER))
    assert (len(body["instances"]), body["count"]) == (tool.MAX_LISTED_INSTANCES, 60)
    assert "first 50" in body["note"]


def test_a_changed_sign_in_method_reaches_the_connection_row(monkeypatch):
    from utils.db import connection_utils

    saved = []
    monkeypatch.setattr(connection_utils, "get_all_user_connections", lambda *a, **k: [{"account_id": "h:6379"}])
    monkeypatch.setattr(connection_utils, "save_connection_metadata", lambda *a, **k: saved.append(k) or True)
    instances.sync_connections("u1", [instances._normalize({"host": "h", "port": 6379, "auth": "entra"})])
    assert [k["connection_method"] for k in saved] == ["entra"]
