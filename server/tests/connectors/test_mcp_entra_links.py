"""Resolving a user's Entra link to a per-user MCP server.

The stored link is scripted here; ``tests/db/test_mcp_user_credentials.py``
runs the same helpers against Postgres.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from connectors.mcp_connector import entra
from connectors.mcp_connector.entra import (
    CacheKey,
    EntraApp,
    EntraConfigError,
    EntraError,
    EntraUnavailable,
    LinkStatus,
    UserTokens,
)
from utils.auth.token_management import McpUserCredential

ORG, USER, LABEL, URL = "org-1", "user-1", "docs", "https://mcp.example.test/mcp"
AUTH = {
    "type": "entra", "tenant_id": "tenant", "client_id": "client",
    "client_secret": "s", "scope": "api://server/access",
}
SERVER = {"label": LABEL, "url": URL, "auth": AUTH}


class _HTTPError(Exception):
    pass


def _reply(status, body):
    return SimpleNamespace(status_code=status, json=lambda: body)


@pytest.fixture
def entra_replies(monkeypatch):
    """Script the token endpoint's replies, in order."""
    replies = []

    def post(*_a, **_k):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(entra, "httpx", SimpleNamespace(post=post, HTTPError=_HTTPError))
    return replies


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        ("invalid_grant", EntraError),
        ("interaction_required", EntraError),
        ("invalid_client", EntraConfigError),
        ("unauthorized_client", EntraConfigError),
        ("invalid_scope", EntraConfigError),
    ],
)
def test_only_a_refused_grant_reads_as_the_users_problem(entra_replies, error, raised):
    entra_replies.append(_reply(400 if error != "invalid_client" else 401, {"error": error}))

    app = EntraApp.model_validate(AUTH)
    with pytest.raises(EntraError) as caught:
        app.grant({"grant_type": "refresh_token"})

    assert type(caught.value) is raised


def test_an_unreachable_entra_is_unavailable(entra_replies):
    entra_replies.append(_HTTPError("connect timeout"))

    app = EntraApp.model_validate(AUTH)
    with pytest.raises(EntraUnavailable):
        app.grant({"grant_type": "refresh_token"})


@pytest.fixture
def store(monkeypatch):
    """One stored link and the credential helpers that read and write it."""
    state = SimpleNamespace(
        link=McpUserCredential("link-1", "ref-1", URL, "client", "linked"),
        statuses=[], updates=[], keep_refresh=True,
    )
    monkeypatch.setattr(entra, "get_org_id_for_user", lambda _u: ORG)
    monkeypatch.setattr(entra, "get_mcp_user_credential", lambda *_a: state.link)
    monkeypatch.setattr(
        entra, "set_mcp_user_credential_status",
        lambda *a: state.statuses.append(a[-2:]),
    )

    def update(user_id, org_id, label, link_id, refresh_token):
        state.updates.append((link_id, refresh_token))
        return state.keep_refresh

    monkeypatch.setattr(entra, "update_mcp_user_credential", update)
    monkeypatch.setattr(
        entra, "get_secrets_backend",
        lambda: SimpleNamespace(get_secret=lambda ref: f"refresh-for-{ref}"),
    )
    return state


def _grant(token="access-1", refresh="refresh-2"):
    return _reply(200, {"access_token": token, "refresh_token": refresh, "expires_in": 3600})


def test_a_refresh_is_kept_for_the_same_link_and_cached(store, entra_replies):
    entra_replies.append(_grant())
    tokens = UserTokens()

    first = tokens.resolve(USER, SERVER)
    again = tokens.resolve(USER, SERVER)

    assert first.status == LinkStatus.LINKED
    assert first.token == "access-1"
    assert first.key.link_id == "link-1"
    assert again.token == "access-1"  # from the cache: no second reply was scripted
    assert store.updates == [("link-1", "refresh-2")]


def test_a_link_revoked_during_its_refresh_is_not_restored_or_cached(store, entra_replies):
    store.keep_refresh = False
    entra_replies.append(_grant())
    tokens = UserTokens()

    assert tokens.resolve(USER, SERVER).status == LinkStatus.NOT_LINKED
    assert tokens.access_tokens == {}


def test_a_replaced_link_never_gets_the_old_links_cached_token(store, entra_replies):
    worker = UserTokens()
    entra_replies.append(_grant("token-of-account-x"))
    assert worker.resolve(USER, SERVER).token == "token-of-account-x"

    # Another worker revoked the link and the user signed in as account Y,
    # with the same server settings.
    store.link = McpUserCredential("link-2", "ref-2", URL, "client", "linked")
    entra_replies.append(_grant("token-of-account-y"))

    resolved = worker.resolve(USER, SERVER)

    assert resolved.token == "token-of-account-y"
    assert resolved.key.link_id == "link-2"


def test_a_rejected_app_keeps_every_users_link(store, entra_replies):
    entra_replies.append(_reply(401, {"error": "invalid_client"}))

    assert UserTokens().resolve(USER, SERVER).status == LinkStatus.UNAVAILABLE
    assert store.statuses == []


def test_a_refused_grant_asks_the_user_to_reconnect(store, entra_replies):
    entra_replies.append(_reply(400, {"error": "invalid_grant"}))

    assert UserTokens().resolve(USER, SERVER).status == LinkStatus.RECONNECT
    assert store.statuses == [("link-1", LinkStatus.RECONNECT)]


def test_an_unreadable_secret_keeps_the_link(store, monkeypatch):
    def missing(_ref):
        raise RuntimeError("secret not found")

    monkeypatch.setattr(entra, "get_secrets_backend", lambda: SimpleNamespace(get_secret=missing))

    assert UserTokens().resolve(USER, SERVER).status == LinkStatus.UNAVAILABLE
    assert store.statuses == []


def test_current_token_is_none_once_the_link_was_replaced(store, entra_replies):
    tokens = UserTokens()
    entra_replies.append(_grant("first"))
    key = tokens.resolve(USER, SERVER).key
    assert tokens.current_token(key, SERVER) == "first"

    store.link = McpUserCredential("link-2", "ref-2", URL, "client", "linked")
    entra_replies.append(_grant("second"))

    assert tokens.current_token(key, SERVER) is None


def test_current_token_is_none_once_the_link_is_gone(store):
    tokens = UserTokens()
    key = CacheKey(ORG, USER, LABEL, URL, "client", "link-1")
    store.link = None

    assert tokens.current_token(key, SERVER) is None


def test_a_route_resolves_in_the_org_it_authorized(store, entra_replies, monkeypatch):
    seen = []
    monkeypatch.setattr(entra, "get_mcp_user_credential", lambda *a: seen.append(a[1]) or store.link)
    entra_replies.append(_grant())

    UserTokens().resolve(USER, SERVER, "org-from-request")
    UserTokens().link_status(USER, SERVER, "org-from-request")

    assert set(seen) == {"org-from-request"}


def test_a_stalled_tool_listing_is_cut_off_and_remembered_as_failed(monkeypatch):
    import asyncio

    async def stalled(*_a, **_k):
        await asyncio.sleep(5)

    monkeypatch.setattr(entra, "probe", stalled)
    monkeypatch.setattr(entra, "LISTING_TIMEOUT_SECONDS", 0.05)
    tokens = UserTokens()
    key = CacheKey(ORG, USER, LABEL, URL, "client", "link-1")

    assert tokens._listed(key, SERVER, "token", ttl_seconds=300) is None
    tools, _ = tokens.tools[key]
    assert tools is None


def _cached_tokens(tokens, *keys):
    for key in keys:
        tokens.access_tokens[key] = ("token", 9e18)


def test_revoking_one_sign_ins_link_forgets_only_that_members_cache(monkeypatch):
    seen = []
    monkeypatch.setattr(
        entra, "delete_mcp_user_credentials", lambda *a, **k: seen.append((a, k)) or [(USER, LABEL)],
    )
    tokens = UserTokens()
    key = CacheKey(ORG, USER, LABEL, URL, "client", "link-1")
    other_member = key._replace(user_id="user-2", link_id="link-9")
    app = key._replace(user_id=None, link_id=None)
    _cached_tokens(tokens, key, other_member, app)

    assert tokens.revoke(USER, ORG, user_id=USER, label=LABEL, link_id="link-1") == 1

    assert seen == [((USER, ORG), {"user_id": USER, "label": LABEL, "link_id": "link-1"})]
    assert set(tokens.access_tokens) == {other_member, app}


def test_removing_a_server_forgets_everything_cached_for_it_even_with_no_links(monkeypatch):
    monkeypatch.setattr(entra, "delete_mcp_user_credentials", lambda *a, **k: [])
    tokens = UserTokens()
    key = CacheKey(ORG, USER, LABEL, URL, "client", "link-1")
    app = key._replace(user_id=None, link_id=None)
    other_server = key._replace(label="wiki")
    _cached_tokens(tokens, key, app, other_server)

    assert tokens.revoke(USER, ORG, label=LABEL) == 0

    assert set(tokens.access_tokens) == {other_server}


def test_revoking_by_row_id_forgets_the_deleted_members_cache(monkeypatch):
    monkeypatch.setattr(entra, "delete_mcp_user_credentials", lambda *a, **k: [("user-2", LABEL)])
    tokens = UserTokens()
    mine = CacheKey(ORG, USER, LABEL, URL, "client", "link-1")
    theirs = mine._replace(user_id="user-2", link_id="link-2")
    _cached_tokens(tokens, mine, theirs)

    assert tokens.revoke(USER, ORG, row_id=7) == 1

    assert set(tokens.access_tokens) == {mine}
