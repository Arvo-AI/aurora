"""Registering a per-user (Entra) MCP server, and linking one's own account to one.

Registration stores an org-wide server, so completing it needs connectors:write
at completion, in the org that started it. Linking is personal and needs read.
Neither the server nor the link is kept unless both can be.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

ORG, OTHER_ORG = "org-1", "org-2"
EDITOR, VIEWER = "u-editor", "u-viewer"
ROLES = {(EDITOR, ORG): "editor", (VIEWER, ORG): "viewer", (EDITOR, OTHER_ORG): "viewer"}
AUTH = {
    "type": "entra", "tenant_id": "tenant", "client_id": "client",
    "client_secret": "s", "scope": "api://server/access",
}
URL = "https://mcp.example.test/mcp"


@pytest.fixture
def web():
    """Flask and the modules under test, imported together (see test_mcp_tokens)."""
    for name in [m for m in sys.modules if m in ("routes.mcp.mcp_routes", "utils.auth.rbac_decorators")]:
        del sys.modules[name]
    return SimpleNamespace(
        flask=importlib.import_module("flask"),
        rbac=importlib.import_module("utils.auth.rbac_decorators"),
        routes=importlib.import_module("routes.mcp.mcp_routes"),
    )


@pytest.fixture
def env(web, monkeypatch):
    routes, rbac = web.routes, web.rbac
    state = SimpleNamespace(
        flows={}, servers={}, links=[], probe_error=None, add_result=(True, "", 200),
        link_error=None, removed=[], revoked=[], remove_error=None,
        read_errors=[], blocked=set(),
    )

    def enforce(user_id, org_id, _resource, action):
        role = ROLES.get((user_id, org_id))
        return role == "editor" or (role == "viewer" and action == "read")

    monkeypatch.setattr(rbac, "enforce_with_reload", enforce)
    monkeypatch.setattr(routes, "enforce_with_reload", enforce)
    # The org's connector access rules: (member, label) pairs an admin blocked.
    monkeypatch.setattr(routes, "access_for", lambda user_id: SimpleNamespace(
        may_use=lambda connector: (user_id, connector.removeprefix("mcp:")) not in state.blocked,
    ))
    monkeypatch.setattr(routes, "list_servers", lambda _u: list(state.servers.values()))
    monkeypatch.setattr(routes.user_tokens, "link_status", lambda *_a: routes.LinkStatus.NOT_LINKED)
    monkeypatch.setattr(rbac, "_audit_auth_failure", lambda *a, **k: None)

    def store_state(state_token, user_id, endpoint, project_id=None, code_verifier=None):
        state.flows[state_token] = {
            "user_id": user_id, "endpoint": endpoint, "project_id": project_id,
            "code_verifier": code_verifier,
        }

    monkeypatch.setattr(routes, "store_oauth2_state", store_state)
    monkeypatch.setattr(routes, "retrieve_oauth2_state", lambda s: state.flows.pop(s, None))
    monkeypatch.setattr(routes, "find_server", lambda _u, label: state.servers.get(label))

    def find_server_strict(_user_id, label):
        if state.read_errors:
            error = state.read_errors.pop(0)
            if error:
                raise error
        return state.servers.get(label)

    monkeypatch.setattr(routes, "find_server_strict", find_server_strict)
    monkeypatch.setattr(
        routes.EntraApp, "grant",
        lambda self, form: {"access_token": "fresh-access", "refresh_token": "fresh-refresh"},
    )

    def probe(url, auth, transport, on_refresh=None):
        state.probed_with = auth
        if state.probe_error:
            raise state.probe_error
        return [{"name": "search"}], "streamable_http"

    monkeypatch.setattr(routes, "_probe_sync", probe)

    def upsert_server(_user_id, server, *, create_only=False):
        assert create_only, "a registration must never replace an existing server"
        ok, error, status = state.add_result
        if ok:
            state.servers[server["label"]] = server
        return ok, error, status

    monkeypatch.setattr(routes, "upsert_server", upsert_server)
    def remove_server(_user_id, label):
        if state.remove_error:
            raise state.remove_error
        state.removed.append(label)
        return state.servers.pop(label, None) is not None

    monkeypatch.setattr(routes, "remove_server", remove_server)
    monkeypatch.setattr(
        routes.user_tokens, "revoke", lambda _actor, org_id, **filters: state.revoked.append((org_id, filters)),
    )

    def link(user_id, org_id, server, grant):
        if state.link_error:
            raise state.link_error
        state.links.append((user_id, org_id, server["label"], grant["refresh_token"]))
        return SimpleNamespace(link_id=f"link-{len(state.links)}")

    monkeypatch.setattr(routes.user_tokens, "link", link)

    app = web.flask.Flask(__name__)
    app.register_blueprint(routes.mcp_bp, url_prefix="/mcp")
    state.client = app.test_client()
    state.routes = routes
    return state


def _as(user_id, org_id=ORG):
    return {"X-User-ID": user_id, "X-Org-ID": org_id}


def _start_registration(env, user_id=EDITOR, org_id=ORG, label="docs"):
    resp = env.client.post(
        "/mcp/servers/entra/start",
        json={"label": label, "url": URL, "tenantId": "tenant", "clientId": "client",
              "clientSecret": "s", "scope": "api://server/access"},
        headers=_as(user_id, org_id),
    )
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["state"]


def _start_link(env, user_id=VIEWER, label="docs"):
    env.servers[label] = {"label": label, "url": URL, "auth": dict(AUTH)}
    resp = env.client.post(f"/mcp/servers/{label}/entra/link", headers=_as(user_id))
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["state"]


def _complete(env, path, state, user_id, org_id=ORG):
    return env.client.post(
        f"/mcp/servers/entra/{path}", json={"code": "c", "state": state}, headers=_as(user_id, org_id)
    )


@pytest.mark.parametrize(
    "path",
    ["/mcp/servers/entra/start", "/mcp/servers/entra/register/complete", "/mcp/servers/entra/complete"],
)
def test_a_body_that_is_not_a_json_object_is_a_400(env, path):
    resp = env.client.post(path, data=json.dumps([1]), content_type="application/json", headers=_as(EDITOR))

    assert resp.status_code == 400


def test_registration_stores_the_server_then_the_registrars_link(env):
    state = _start_registration(env)

    resp = _complete(env, "register/complete", state, EDITOR)

    assert resp.status_code == 200, resp.get_json()
    assert "docs" in env.servers
    assert env.probed_with == {"type": "bearer", "token": "fresh-access"}
    assert env.links == [(EDITOR, ORG, "docs", "fresh-refresh")]


def test_a_registrar_who_lost_write_access_cannot_complete(env, monkeypatch):
    state = _start_registration(env)
    monkeypatch.setitem(ROLES, (EDITOR, ORG), "viewer")

    resp = _complete(env, "register/complete", state, EDITOR)

    assert resp.status_code == 403
    assert env.servers == {}
    assert env.links == []


def test_a_registration_cannot_be_completed_through_the_link_route(env):
    state = _start_registration(env)

    resp = _complete(env, "complete", state, EDITOR)

    assert resp.status_code == 400
    assert env.servers == {}
    assert env.links == []


def test_a_registration_cannot_be_completed_in_another_org(env, monkeypatch):
    state = _start_registration(env)
    # Even where the registrar may write.
    monkeypatch.setitem(ROLES, (EDITOR, OTHER_ORG), "editor")

    resp = _complete(env, "register/complete", state, EDITOR, org_id=OTHER_ORG)

    assert resp.status_code == 400
    assert env.servers == {}
    assert env.links == []


def test_a_server_that_refuses_the_registrar_leaves_no_link(env):
    from connectors.mcp_connector.client import MCPAuthError

    env.probe_error = MCPAuthError("401 from the server")
    state = _start_registration(env)

    resp = _complete(env, "register/complete", state, EDITOR)

    assert resp.status_code == 400
    assert env.servers == {}
    assert env.links == []


def test_a_second_registration_of_the_same_label_is_a_409_and_changes_nothing(env):
    state = _start_registration(env)
    env.add_result = (False, "A server labelled 'docs' already exists", 409)

    resp = _complete(env, "register/complete", state, EDITOR)

    assert resp.status_code == 409
    assert env.links == []


def test_a_link_that_cannot_be_kept_removes_the_new_server_and_its_links(env):
    state = _start_registration(env)
    env.link_error = RuntimeError("vault down")

    resp = _complete(env, "register/complete", state, EDITOR)

    assert resp.status_code == 500
    assert "not added" in resp.get_json()["error"]
    assert env.removed == ["docs"]
    assert env.servers == {}
    # Another member may have linked while the server was visible.
    assert env.revoked == [(ORG, {"label": "docs"})]


def test_a_rollback_that_cannot_remove_the_server_says_so(env):
    state = _start_registration(env)
    env.link_error = RuntimeError("vault down")
    env.remove_error = RuntimeError("vault down")

    resp = _complete(env, "register/complete", state, EDITOR)

    assert resp.status_code == 500
    assert "The server was added" in resp.get_json()["error"]
    assert env.revoked == []


def test_a_viewer_links_their_own_account(env):
    state = _start_link(env)

    resp = _complete(env, "complete", state, VIEWER)

    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json() == {"success": True, "linked": True}
    assert env.links == [(VIEWER, ORG, "docs", "fresh-refresh")]


def test_a_link_to_a_server_reconfigured_during_sign_in_is_refused(env):
    state = _start_link(env)
    env.servers["docs"] = {"label": "docs", "url": URL, "auth": {**AUTH, "client_id": "another"}}

    resp = _complete(env, "complete", state, VIEWER)

    assert resp.status_code == 409
    assert env.links == []


def test_a_link_to_a_server_recreated_with_another_scope_is_refused(env):
    state = _start_link(env)
    env.servers["docs"] = {"label": "docs", "url": URL, "auth": {**AUTH, "scope": "api://other/access"}}

    resp = _complete(env, "complete", state, VIEWER)

    assert resp.status_code == 409
    assert env.links == []


def test_a_link_kept_while_the_server_was_removed_is_undone(env, monkeypatch):
    state = _start_link(env)
    link = env.routes.user_tokens.link

    def link_then_server_removed(*args):
        key = link(*args)
        env.servers.pop("docs")
        return key

    monkeypatch.setattr(env.routes.user_tokens, "link", link_then_server_removed)

    resp = _complete(env, "complete", state, VIEWER)

    assert resp.status_code == 409
    # Only the link this sign-in created.
    assert env.revoked == [(ORG, {"user_id": VIEWER, "label": "docs", "link_id": "link-1"})]


def test_a_server_list_that_cannot_be_read_before_linking_is_a_503(env):
    state = _start_link(env)
    env.read_errors = [RuntimeError("vault sealed")]

    resp = _complete(env, "complete", state, VIEWER)

    assert resp.status_code == 503
    assert env.links == []


def test_a_failed_re_read_after_linking_undoes_the_link(env):
    state = _start_link(env)
    env.read_errors = [None, RuntimeError("vault sealed")]

    resp = _complete(env, "complete", state, VIEWER)

    assert resp.status_code == 503
    # Not known to still be there, so not kept: the user tries again.
    assert env.revoked == [(ORG, {"user_id": VIEWER, "label": "docs", "link_id": "link-1"})]


def test_a_link_state_cannot_register_a_server(env):
    state = _start_link(env, user_id=EDITOR)

    resp = _complete(env, "register/complete", state, EDITOR)

    assert resp.status_code == 400
    assert env.links == []


def test_unlinking_revokes_only_the_callers_own_link(env, monkeypatch):
    revoked = []
    monkeypatch.setattr(
        env.routes.user_tokens, "revoke",
        lambda actor, org_id, **filters: revoked.append((actor, org_id, filters)) or 1,
    )

    resp = env.client.delete("/mcp/servers/Docs/entra/link", headers=_as(VIEWER))

    assert resp.status_code == 200
    assert revoked == [(VIEWER, ORG, {"user_id": VIEWER, "label": "docs"})]


def test_an_editor_revokes_a_members_link_by_its_id_and_a_viewer_cannot(env, monkeypatch):
    revoked = []
    monkeypatch.setattr(
        env.routes.user_tokens, "revoke",
        lambda actor, org_id, **filters: revoked.append((actor, org_id, filters)) or 1,
    )

    assert env.client.delete("/mcp/links/7", headers=_as(VIEWER)).status_code == 403
    assert env.client.delete("/mcp/links/7", headers=_as(EDITOR)).status_code == 200

    assert revoked == [(EDITOR, ORG, {"row_id": 7})]


def _listed(env, user_id):
    resp = env.client.get("/mcp/servers", headers=_as(user_id))
    assert resp.status_code == 200
    return {s["label"]: s for s in resp.get_json()["servers"]}


def test_a_viewer_blocked_from_a_server_neither_sees_nor_links_it(env):
    env.servers["docs"] = {"label": "docs", "url": URL, "auth": dict(AUTH)}
    env.blocked.add((VIEWER, "docs"))

    assert _listed(env, VIEWER) == {}
    resp = env.client.post("/mcp/servers/docs/entra/link", headers=_as(VIEWER))
    assert resp.status_code == 404


def test_an_editor_blocked_from_a_server_still_manages_it_but_cannot_link(env):
    env.servers["docs"] = {"label": "docs", "url": URL, "auth": dict(AUTH)}
    env.blocked.add((EDITOR, "docs"))

    listed = _listed(env, EDITOR)
    assert "docs" in listed
    assert "link" not in listed["docs"]
    assert env.client.post("/mcp/servers/docs/entra/link", headers=_as(EDITOR)).status_code == 404


def test_a_member_who_may_use_a_server_sees_their_link_status(env):
    env.servers["docs"] = {"label": "docs", "url": URL, "auth": dict(AUTH)}

    assert _listed(env, VIEWER)["docs"]["link"] == "not_linked"


def test_a_block_added_during_sign_in_keeps_no_link(env):
    state = _start_link(env)
    env.blocked.add((VIEWER, "docs"))

    resp = _complete(env, "complete", state, VIEWER)

    assert resp.status_code == 404
    assert env.links == []


def test_a_block_added_while_the_link_was_stored_undoes_it(env, monkeypatch):
    state = _start_link(env)
    link = env.routes.user_tokens.link

    def link_then_blocked(*args):
        key = link(*args)
        env.blocked.add((VIEWER, "docs"))
        return key

    monkeypatch.setattr(env.routes.user_tokens, "link", link_then_blocked)

    resp = _complete(env, "complete", state, VIEWER)

    assert resp.status_code == 404
    assert env.revoked == [(ORG, {"user_id": VIEWER, "label": "docs", "link_id": "link-1"})]
