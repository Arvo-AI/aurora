"""Per-user Microsoft Entra ID sign-in for custom MCP servers.

A server registered with ``entra`` auth stores only the Entra app settings.
Each user links their own account once (authorization code + PKCE,
``offline_access``) and every run calls the server with that user's token, so a
server that authorizes by the caller's Entra roles sees the real user.

Entra has no dynamic client registration and its v2 endpoint takes scopes, not
RFC 8707 ``resource``, so the generic flow in ``oauth.py`` does not fit.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hashlib
import json
import logging
import secrets
import threading
import time
from typing import Any, Literal, NamedTuple
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from connectors.mcp_connector.client import MCPAuthError, MCPConnectionError, probe
from connectors.mcp_connector.enums import GrantType, LinkStatus
from utils.auth.stateless_auth import get_org_id_for_user
from utils.auth.token_management import (
    delete_mcp_user_credential_by_id,
    delete_mcp_user_credentials,
    get_mcp_user_credential,
    list_mcp_user_credentials,
    mark_mcp_user_credential_used,
    set_mcp_user_credential_status,
    store_mcp_user_credential,
    update_mcp_user_credential,
)
from utils.log_sanitizer import sanitize
from utils.secrets import get_secrets_backend

logger = logging.getLogger(__name__)

AUTHORITY = "https://login.microsoftonline.com"
ENTRA_ID = r"^[A-Za-z0-9.-]{1,253}$"


def is_entra(auth: dict[str, Any] | None) -> bool:
    return bool(auth) and auth.get("type") == "entra"


class EntraError(Exception):
    """Entra refused a token request. The message is safe to show."""


class EntraUnavailable(EntraError):
    """Entra could not be asked, or did not reply with a token response.

    Unlike a refusal this says nothing about the user's link, so the link is kept.
    """


class EntraConfigError(EntraError):
    """Entra refused the app, not the user's grant: an expired client secret
    (``invalid_client``), a scope the app may not ask for, and the like.

    Signing in again cannot fix it, so a user's link is kept.
    """


# OAuth errors that mean the user's own grant is no longer good. They share an
# HTTP status with app-configuration errors, so only the ``error`` field tells.
GRANT_REFUSALS = frozenset(
    {"invalid_grant", "interaction_required", "consent_required", "login_required"}
)


class EntraApp(BaseModel):
    """The Entra app Aurora signs users in with, stored as the server's auth.

    Validates the registration form (camelCase) and the stored blob (snake_case).
    """

    model_config = ConfigDict(
        frozen=True, alias_generator=to_camel, populate_by_name=True
    )

    type: Literal["entra"] = "entra"
    tenant_id: str = Field(pattern=ENTRA_ID)
    client_id: str = Field(pattern=ENTRA_ID)
    client_secret: str = Field(min_length=1)
    scope: str = Field(pattern=r"^\S+$")
    """One delegated scope of the MCP server's app, e.g. ``api://<app-id>/access``."""

    @property
    def scopes(self) -> str:
        return f"{self.scope} offline_access"

    @property
    def app_scope(self) -> str:
        """The server's app as a resource, for the app's own client-credentials token."""
        return f"{self.scope.rsplit('/', 1)[0]}/.default"

    def authorize_url(self, redirect_uri: str, state: str) -> tuple[str, str]:
        """The sign-in URL and the PKCE verifier that redeems its code."""
        verifier = secrets.token_urlsafe(64)[:128]
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        query = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": self.scopes,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "prompt": "select_account",
            }
        )
        return f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/authorize?{query}", verifier

    def grant(self, form: dict[str, str]) -> dict[str, Any]:
        """POST a grant to the tenant's token endpoint as a confidential client."""
        try:
            response = httpx.post(
                f"{AUTHORITY}/{self.tenant_id}/oauth2/v2.0/token",
                data={
                    "scope": self.scopes,
                    **form,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                headers={"Accept": "application/json"},
                timeout=15.0,
            )
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise EntraUnavailable(
                f"Entra did not answer ({type(exc).__name__})."
            ) from exc
        match response.status_code, body:
            case 200, {"access_token": str()}:
                return body
            case 400 | 401 | 403, {"error": str() as error}:
                # Entra's error code (AADSTS65001 is missing consent) is what an admin acts on.
                detail = str(body.get("error_description") or "").split("\r\n")[0][:240]
                refused = EntraError if error in GRANT_REFUSALS else EntraConfigError
                raise refused(
                    f"Entra refused the token request ({error}). {detail}".strip()
                )
            case status, _:
                raise EntraUnavailable(
                    f"Entra returned an unusable reply (HTTP {status})."
                )


def roles_claim(access_token: str) -> list[str]:
    """The ``roles`` claim of an access token Entra issued to this app, or [].

    Read without checking the signature: the token came from Entra's token endpoint over
    TLS in reply to our own request, and the MCP server verifies it when it receives it.
    """
    try:
        payload = access_token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except (IndexError, ValueError) as exc:
        raise EntraUnavailable(
            "Entra returned an access token that is not a JWT."
        ) from exc
    match claims:
        case {"roles": list() as roles}:
            return [role for role in roles if isinstance(role, str) and role]
        case _:
            return []


FAILED_LISTING_TTL_SECONDS = 60
# A listing runs before the call it serves, which has its own 60-second budget.
# Bounded inside the listing's event loop, so the probe is cancelled, not abandoned.
LISTING_TIMEOUT_SECONDS = 20
TOKEN_SKEW_SECONDS = 120


class CacheKey(NamedTuple):
    """One credential or tool list: never shared across orgs, users, servers or links.

    ``user_id`` and ``link_id`` are None for the Entra app's own token. ``link_id``
    is new on every sign-in, so what was cached for a revoked or replaced link is
    never found again, on any worker.
    """

    org_id: str | None
    user_id: str | None
    label: str
    url: str
    client_id: str
    link_id: str | None = None


class Resolution(NamedTuple):
    """Where one user stands with one per-user server.

    ``reconnect``: Entra refused the stored grant, so the user must sign in again.
    ``unavailable``: Entra could not be asked, or refused the app itself; the link is kept.
    """

    status: LinkStatus
    token: str | None = None
    key: CacheKey | None = None


class UserTokens:
    """Each user's own Entra credential for each per-user server.

    The credential itself is kept through the per-user MCP helpers in
    ``utils.auth.token_management``; ``mcp_user_credentials.status`` is the
    outcome of the last time the link was resolved. Access tokens and each user's
    tool list are cached in memory.

    Methods called from a route take the ``org_id`` the route's RBAC check
    authorized; the agent, which has no request, resolves it from the user.
    """

    lock: threading.Lock
    access_tokens: dict[CacheKey, tuple[str, float]]
    tools: dict[CacheKey, tuple[list[dict[str, Any]] | None, float]]
    """A ``None`` tool list is a failed listing, remembered until its time is up."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.access_tokens = {}
        self.tools = {}

    @staticmethod
    def _org(user_id: str, org_id: str | None) -> str | None:
        return org_id or get_org_id_for_user(user_id)

    def link_status(
        self, user_id: str, server: dict[str, Any], org_id: str | None = None
    ) -> LinkStatus:
        """The stored outcome of the link's last resolution. Reads the database only, never Entra."""
        org_id = self._org(user_id, org_id)
        link = get_mcp_user_credential(user_id, org_id, server["label"]) if org_id else None
        if link is None:
            return LinkStatus.NOT_LINKED
        if (link.server_url, link.client_id) != (server["url"], server["auth"]["client_id"]):
            return LinkStatus.RECONNECT
        return LinkStatus(link.status)

    def link(
        self, user_id: str, org_id: str, server: dict[str, Any], grant: dict[str, Any]
    ) -> CacheKey:
        """Keep a fresh sign-in as the user's new link to this server."""
        refresh_token = grant.get("refresh_token")
        if not refresh_token:
            raise EntraError("Entra did not issue a refresh token.")
        label, client_id = server["label"], server["auth"]["client_id"]
        link_id = store_mcp_user_credential(
            user_id, org_id, label, refresh_token, server["url"], client_id
        )
        self._forget(org_id, label, user_id)
        key = CacheKey(org_id, user_id, label, server["url"], client_id, link_id)
        self._cache(key, grant)
        return key

    def unlink(self, user_id: str, org_id: str, label: str) -> bool:
        return self.revoke(user_id, org_id, user_id, label)

    def unlink_exact(self, key: CacheKey) -> bool:
        """Delete the one sign-in's link ``key`` names, and nothing newer for the same server."""
        deleted = delete_mcp_user_credentials(
            key.user_id, key.org_id, user_id=key.user_id, label=key.label, link_id=key.link_id
        )
        with self.lock:
            self.access_tokens.pop(key, None)
            self.tools.pop(key, None)
        return deleted > 0

    def revoke(self, actor: str, org_id: str, member: str, label: str) -> bool:
        deleted = delete_mcp_user_credentials(actor, org_id, user_id=member, label=label)
        self._forget(org_id, label, member)
        return deleted > 0

    def revoke_by_id(self, actor: str, org_id: str, row_id: int) -> bool:
        """Revoke one member's link by its row id, the handle the member-links list returns."""
        deleted = delete_mcp_user_credential_by_id(actor, org_id, row_id)
        if deleted is None:
            return False
        member, label = deleted
        self._forget(org_id, label, member)
        return True

    def drop_server(self, actor: str, org_id: str, label: str) -> None:
        delete_mcp_user_credentials(actor, org_id, label=label)
        self._forget(org_id, label)

    def links(self, actor: str, org_id: str) -> list[dict[str, Any]]:
        return list_mcp_user_credentials(actor, org_id)

    def mark_used(self, key: CacheKey) -> None:
        """Record a successful call on the link. Best-effort: never fails the call."""
        if key.user_id is None or key.link_id is None or key.org_id is None:
            return
        try:
            mark_mcp_user_credential_used(key.user_id, key.org_id, key.label, key.link_id)
        except Exception as exc:
            logger.warning(
                "[MCP] Could not record the use of '%s': %s",
                sanitize(key.label), type(exc).__name__,
            )

    def _forget(self, org_id: str | None, label: str, user_id: str | None = None) -> None:
        """Drop cached tokens and tool lists for a label in an org: one user's, or everyone's."""
        with self.lock:
            for cache in (self.access_tokens, self.tools):
                for key in [
                    k
                    for k in cache
                    if k.org_id == org_id and k.label == label
                    and (user_id is None or k.user_id == user_id)
                ]:
                    del cache[key]

    def _cached(self, key: CacheKey) -> str | None:
        """A cached access token that stays valid for TOKEN_SKEW_SECONDS more, so it never lapses mid-call."""
        with self.lock:
            token, expires = self.access_tokens.get(key, ("", 0.0))
        return token if expires - TOKEN_SKEW_SECONDS > time.time() else None

    def _cache(self, key: CacheKey, grant: dict[str, Any]) -> None:
        now = time.time()
        with self.lock:
            # Keys of replaced links are never read again; let them go once expired.
            for stale in [k for k, (_, expires) in self.access_tokens.items() if expires <= now]:
                del self.access_tokens[stale]
            self.access_tokens[key] = (
                grant["access_token"],
                now + float(grant.get("expires_in", 3600)),
            )

    def resolve(
        self, user_id: str, server: dict[str, Any], org_id: str | None = None
    ) -> Resolution:
        """A current access token for this user, or why there is none."""
        org_id = self._org(user_id, org_id)
        label, url, client_id = server["label"], server["url"], server["auth"]["client_id"]
        link = get_mcp_user_credential(user_id, org_id, label) if org_id else None
        if link is None:
            return Resolution(LinkStatus.NOT_LINKED)
        if (link.server_url, link.client_id) != (url, client_id) or link.status == LinkStatus.RECONNECT:
            return Resolution(LinkStatus.RECONNECT)
        key = CacheKey(org_id, user_id, label, url, client_id, link.link_id)
        if token := self._cached(key):
            return Resolution(LinkStatus.LINKED, token, key)
        try:
            refresh_token = get_secrets_backend().get_secret(link.secret_ref)
            grant = EntraApp.model_validate(server["auth"]).grant(
                {"grant_type": GrantType.REFRESH_TOKEN, "refresh_token": refresh_token}
            )
        except EntraConfigError as exc:
            logger.warning(
                "[MCP] Entra refused the app for '%s', keeping the link: %s",
                sanitize(label), sanitize(exc),
            )
            return Resolution(LinkStatus.UNAVAILABLE)
        except EntraUnavailable as exc:
            logger.warning(
                "[MCP] Entra is unavailable for '%s': %s", sanitize(label), sanitize(exc)
            )
            return Resolution(LinkStatus.UNAVAILABLE)
        except EntraError as exc:
            logger.warning(
                "[MCP] Entra refused the refresh for '%s': %s", sanitize(label), sanitize(exc)
            )
            set_mcp_user_credential_status(
                user_id, org_id, label, link.link_id, LinkStatus.RECONNECT
            )
            return Resolution(LinkStatus.RECONNECT)
        except Exception as exc:
            # The secret could not be read: the backend is down, or the link is
            # being revoked right now. Neither says the grant is bad.
            logger.warning(
                "[MCP] Could not read the credential for '%s': %s",
                sanitize(label), type(exc).__name__,
            )
            return Resolution(LinkStatus.UNAVAILABLE)
        if not self._still_linked(user_id, org_id, label, link.link_id, grant):
            # Revoked or replaced while the refresh was in flight: the grant is discarded.
            return Resolution(LinkStatus.NOT_LINKED)
        self._cache(key, grant)
        return Resolution(LinkStatus.LINKED, grant["access_token"], key)

    @staticmethod
    def _still_linked(
        user_id: str, org_id: str, label: str, link_id: str, grant: dict[str, Any]
    ) -> bool:
        """Keep a rotated refresh token, only for the same link. False when it is gone."""
        if rotated := grant.get("refresh_token"):
            return update_mcp_user_credential(user_id, org_id, label, link_id, rotated)
        link = get_mcp_user_credential(user_id, org_id, label)
        return link is not None and link.link_id == link_id

    def current_token(self, key: CacheKey, server: dict[str, Any]) -> str | None:
        """A current token for exactly this link, or None when it changed or is gone.

        For a call that waited, e.g. on the user's confirmation: the token it was
        listed with may have expired, and the link may have been revoked meanwhile.
        """
        if key.user_id is None:
            try:
                return self._app_token(key, server)
            except EntraError:
                return None
        match self.resolve(key.user_id, server, key.org_id):
            case Resolution(LinkStatus.LINKED, str() as token, resolved) if resolved == key:
                return token
            case _:
                return None

    def as_user(
        self, user_id: str, server: dict[str, Any], *, ttl_seconds: int = 300
    ) -> dict[str, Any] | None:
        """The server with this user's bearer token and the tools it lists for them.

        ttl_seconds: how long a user's tool list is reused, so a server redeploy shows within minutes.
        """
        match self.resolve(user_id, server):
            case Resolution(LinkStatus.LINKED, str() as token, CacheKey() as key):
                return self._listed(key, server, token, ttl_seconds)
            case _:
                return None

    def _app_token(self, key: CacheKey, server: dict[str, Any]) -> str:
        if token := self._cached(key):
            return token
        app = EntraApp.model_validate(server["auth"])
        grant = app.grant({"grant_type": GrantType.CLIENT_CREDENTIALS, "scope": app.app_scope})
        self._cache(key, grant)
        return grant["access_token"]

    def as_app(
        self, user_id: str, server: dict[str, Any], *, ttl_seconds: int = 300
    ) -> dict[str, Any] | None:
        """The server with the Entra app's own token, for a run no person started.

        None when the token carries no app role, since the server would refuse it for
        every tool, or when Entra could not be asked.
        """
        key = CacheKey(
            get_org_id_for_user(user_id), None, server["label"], server["url"],
            server["auth"]["client_id"],
        )
        try:
            token = self._app_token(key, server)
            roles = roles_claim(token)
        except EntraError as exc:
            logger.warning(
                "[MCP] No app token for '%s': %s",
                sanitize(server["label"]),
                sanitize(exc),
            )
            return None
        if not roles:
            logger.info(
                "[MCP] Skipped '%s' for a run no person started: the app has no role on it",
                sanitize(server["label"]),
            )
            return None
        return self._listed(key, server, token, ttl_seconds)

    def _listed(
        self,
        key: CacheKey,
        server: dict[str, Any],
        token: str,
        ttl_seconds: int,
    ) -> dict[str, Any] | None:
        """The server with this token and its tool list, or None while its listing is failing.

        A failed listing is remembered for FAILED_LISTING_TTL_SECONDS, so an unreachable
        server is not probed on every MCP call. The result carries the link and the
        stored settings, so a call can check the link again before it is sent.
        """
        auth = {"type": "bearer", "token": token}
        with self.lock:
            tools, expires = self.tools.get(key, (None, 0.0))
        if expires <= time.time():
            # Callers are sync and may already be inside an event loop.
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                listing = pool.submit(
                    asyncio.run,
                    asyncio.wait_for(
                        probe(server["url"], auth, server.get("transport", "auto")),
                        timeout=LISTING_TIMEOUT_SECONDS,
                    ),
                )
            try:
                tools, _ = listing.result()
                ttl = ttl_seconds
            except (ValueError, MCPAuthError, MCPConnectionError, TimeoutError) as exc:
                # One unreachable server must not take the others out of the listing.
                logger.warning(
                    "[MCP] Listing tools for '%s' failed: %s",
                    sanitize(server["label"]),
                    sanitize(exc),
                )
                tools, ttl = None, FAILED_LISTING_TTL_SECONDS
            now = time.time()
            with self.lock:
                for stale in [k for k, (_, until) in self.tools.items() if until <= now]:
                    del self.tools[stale]
                self.tools[key] = (tools, now + ttl)
        if tools is None:
            return None
        return {**server, "auth": auth, "tools": tools, "entra_link": key, "entra_server": server}


user_tokens = UserTokens()
