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
from utils.auth.stateless_auth import get_org_id_for_user, set_rls_context
from utils.db.connection_pool import db_pool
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
                raise EntraError(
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
TOKEN_SKEW_SECONDS = 120


class Resolution(NamedTuple):
    """Where one user stands with one per-user server.

    ``reconnect``: Entra refused the stored grant, so the user must sign in again.
    ``unavailable``: Entra could not be asked, and the link is kept.
    """

    status: LinkStatus
    token: str | None = None


class CacheKey(NamedTuple):
    """One credential or tool list: never shared across orgs, users or servers.

    ``user_id`` is None for the Entra app's own token.
    """

    org_id: str | None
    user_id: str | None
    label: str
    url: str
    client_id: str


class UserTokens:
    """Each user's own Entra credential for each per-user server.

    The refresh token lives in the secrets backend, referenced from
    ``mcp_user_credentials``, whose ``status`` is the outcome of the last time the
    link was resolved. Access tokens and each user's tool list are cached in memory.
    """

    lock: threading.Lock
    access_tokens: dict[CacheKey, tuple[str, float]]
    tools: dict[CacheKey, tuple[list[dict[str, Any]] | None, float]]
    """A ``None`` tool list is a failed listing, remembered until its time is up."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.access_tokens = {}
        self.tools = {}

    def _link(self, user_id: str, label: str) -> tuple[str, str, str, str] | None:
        with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[MCP]")
            cursor.execute(
                "SELECT secret_ref, server_url, client_id, status FROM mcp_user_credentials "
                "WHERE org_id = %s AND user_id = %s AND label = %s",
                (org_id, user_id, label),
            )
            return cursor.fetchone()

    def link_status(self, user_id: str, server: dict[str, Any]) -> LinkStatus:
        """The stored outcome of the link's last resolution. Reads the database only, never Entra."""
        link = self._link(user_id, server["label"])
        if link is None:
            return LinkStatus.NOT_LINKED
        _, url, client_id, status = link
        if (url, client_id) != (server["url"], server["auth"]["client_id"]):
            return LinkStatus.RECONNECT
        return LinkStatus(status)

    def remember(self, user_id: str, server: dict[str, Any], token: dict[str, Any]) -> None:
        """Keep a fresh grant's refresh token in the secrets backend, mark the link linked and drop what was cached for it."""
        if refresh_token := token.get("refresh_token"):
            label = server["label"]
            org_id = get_org_id_for_user(user_id)
            name = (
                "aurora-mcp-user-"
                + hashlib.sha256(f"{org_id}|{user_id}|{label}".encode()).hexdigest()[
                    :40
                ]
            )
            ref = get_secrets_backend().store_secret(name, refresh_token)
            with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
                set_rls_context(
                    cursor, conn, user_id, org_id=org_id, log_prefix="[MCP]"
                )
                cursor.execute(
                    "INSERT INTO mcp_user_credentials (org_id, user_id, label, secret_ref, server_url, client_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (org_id, user_id, label) DO UPDATE SET secret_ref = EXCLUDED.secret_ref, "
                    "server_url = EXCLUDED.server_url, client_id = EXCLUDED.client_id, "
                    "status = 'linked', updated_at = NOW()",
                    (org_id, user_id, label, ref, server["url"], server["auth"]["client_id"]),
                )
                conn.commit()
            self._forget(org_id, label, user_id)

    def unlink(self, user_id: str, label: str) -> bool:
        return self.revoke(user_id, user_id, label)

    def revoke(self, actor: str, member: str, label: str) -> bool:
        return self._delete_links(actor, "user_id = %s AND label = %s", (member, label))

    def drop_server(self, actor: str, label: str) -> None:
        self._delete_links(actor, "label = %s", (label,))

    def _delete_links(self, actor: str, condition: str, values: tuple[str, ...]) -> bool:
        with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, actor, log_prefix="[MCP]")
            cursor.execute(
                f"DELETE FROM mcp_user_credentials WHERE org_id = %s AND {condition} RETURNING secret_ref",
                (org_id, *values),
            )
            refs = cursor.fetchall()
            conn.commit()
        delete_link_secrets(refs)
        return bool(refs)

    def links(self, actor: str) -> list[dict[str, Any]]:
        with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, actor, log_prefix="[MCP]")
            cursor.execute(
                "SELECT c.user_id, u.email, c.label, c.created_at, c.last_used_at "
                "FROM mcp_user_credentials c JOIN users u ON u.id = c.user_id AND u.org_id = c.org_id "
                "WHERE c.org_id = %s ORDER BY c.label, u.email",
                (org_id,),
            )
            return [
                {"user": user, "displayName": email, "server": label, "linkedAt": linked.isoformat(),
                 "lastUsedAt": used.isoformat() if used else None}
                for user, email, label, linked, used in cursor.fetchall()
            ]

    def mark_used(self, key: CacheKey) -> None:
        with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
            set_rls_context(cursor, conn, key.user_id, org_id=key.org_id, log_prefix="[MCP]")
            cursor.execute(
                "UPDATE mcp_user_credentials SET last_used_at = NOW() WHERE org_id = %s "
                "AND user_id = %s AND label = %s AND server_url = %s AND client_id = %s",
                key,
            )
            conn.commit()

    def _mark_reconnect(self, user_id: str, label: str) -> None:
        with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[MCP]")
            cursor.execute(
                "UPDATE mcp_user_credentials SET status = 'reconnect' WHERE org_id = %s AND user_id = %s AND label = %s",
                (org_id, user_id, label),
            )
            conn.commit()

    def _key(self, user_id: str, server: dict[str, Any]) -> CacheKey:
        return CacheKey(
            get_org_id_for_user(user_id), user_id, server["label"], server["url"],
            server["auth"]["client_id"],
        )

    def _forget(self, org_id: str | None, label: str, user_id: str) -> None:
        """Drop one user's cached tokens and tool lists for a label in an org."""
        with self.lock:
            for cache in (self.access_tokens, self.tools):
                for key in [
                    k
                    for k in cache
                    if k.org_id == org_id and k.label == label and k.user_id == user_id
                ]:
                    del cache[key]

    def _cached(self, key: CacheKey) -> str | None:
        """A cached access token that stays valid for TOKEN_SKEW_SECONDS more, so it never lapses mid-call."""
        with self.lock:
            token, expires = self.access_tokens.get(key, ("", 0.0))
        return token if expires - TOKEN_SKEW_SECONDS > time.time() else None

    def _cache(self, key: CacheKey, grant: dict[str, Any]) -> None:
        with self.lock:
            self.access_tokens[key] = (
                grant["access_token"],
                time.time() + float(grant.get("expires_in", 3600)),
            )

    def resolve(self, user_id: str, server: dict[str, Any]) -> Resolution:
        """A current access token for this user, or why there is none."""
        key = self._key(user_id, server)
        link = self._link(user_id, key.label)
        if link is None:
            return Resolution(LinkStatus.NOT_LINKED)
        ref, url, client_id, status = link
        if (url, client_id) != (key.url, key.client_id) or status == LinkStatus.RECONNECT:
            return Resolution(LinkStatus.RECONNECT)
        if token := self._cached(key):
            return Resolution(LinkStatus.LINKED, token)
        refresh_token = get_secrets_backend().get_secret(ref)
        try:
            grant = EntraApp.model_validate(server["auth"]).grant(
                {"grant_type": GrantType.REFRESH_TOKEN, "refresh_token": refresh_token}
            )
        except EntraUnavailable as exc:
            logger.warning(
                "[MCP] Entra is unavailable for '%s': %s",
                sanitize(server["label"]),
                sanitize(exc),
            )
            return Resolution(LinkStatus.UNAVAILABLE)
        except EntraError as exc:
            logger.warning(
                "[MCP] Entra refused the refresh for '%s': %s",
                sanitize(server["label"]),
                sanitize(exc),
            )
            self._mark_reconnect(user_id, server["label"])
            return Resolution(LinkStatus.RECONNECT)
        self.remember(user_id, server, grant)
        self._cache(key, grant)
        return Resolution(LinkStatus.LINKED, grant["access_token"])

    def as_user(
        self, user_id: str, server: dict[str, Any], *, ttl_seconds: int = 300
    ) -> dict[str, Any] | None:
        """The server with this user's bearer token and the tools it lists for them.

        ttl_seconds: how long a user's tool list is reused, so a server redeploy shows within minutes.
        """
        match self.resolve(user_id, server):
            case Resolution(LinkStatus.LINKED, str() as token):
                key = self._key(user_id, server)
                if listed := self._listed(key, server, token, ttl_seconds):
                    return {**listed, "entra_user_link": key}
                return None
            case _:
                return None

    def as_app(
        self, user_id: str, server: dict[str, Any], *, ttl_seconds: int = 300
    ) -> dict[str, Any] | None:
        """The server with the Entra app's own token, for a run no person started.

        None when the token carries no app role, since the server would refuse it for
        every tool, or when Entra could not be asked.
        """
        key = self._key(user_id, server)._replace(user_id=None)
        try:
            token = self._cached(key)
            if token is None:
                app = EntraApp.model_validate(server["auth"])
                grant = app.grant(
                    {"grant_type": GrantType.CLIENT_CREDENTIALS, "scope": app.app_scope}
                )
                self._cache(key, grant)
                token = grant["access_token"]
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
        server is not probed on every MCP call.
        """
        auth = {"type": "bearer", "token": token}
        with self.lock:
            tools, expires = self.tools.get(key, (None, 0.0))
        if expires <= time.time():
            # Callers are sync and may already be inside an event loop.
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                listing = pool.submit(
                    asyncio.run,
                    probe(server["url"], auth, server.get("transport", "auto")),
                )
            try:
                tools, _ = listing.result()
                ttl = ttl_seconds
            except (ValueError, MCPAuthError, MCPConnectionError) as exc:
                # One unreachable server must not take the others out of the listing.
                logger.warning(
                    "[MCP] Listing tools for '%s' failed: %s",
                    sanitize(server["label"]),
                    sanitize(exc),
                )
                tools, ttl = None, FAILED_LISTING_TTL_SECONDS
            with self.lock:
                self.tools[key] = (tools, time.time() + ttl)
        return None if tools is None else {**server, "auth": auth, "tools": tools}


def delete_link_secrets(rows: list[tuple[str]]) -> None:
    for (ref,) in rows:
        get_secrets_backend().delete_secret(ref)


user_tokens = UserTokens()
