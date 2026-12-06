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
    return claims.get("roles") or []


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

    def secret_ref(self, user_id: str, label: str) -> str | None:
        with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[MCP]")
            cursor.execute(
                "SELECT secret_ref FROM mcp_user_credentials WHERE org_id = %s AND user_id = %s AND label = %s",
                (org_id, user_id, label),
            )
            row = cursor.fetchone()
            return row[0] if row else None

    def link_status(self, user_id: str, label: str) -> LinkStatus:
        """The stored outcome of the link's last resolution. Reads the database only, never Entra."""
        with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[MCP]")
            cursor.execute(
                "SELECT status FROM mcp_user_credentials WHERE org_id = %s AND user_id = %s AND label = %s",
                (org_id, user_id, label),
            )
            row = cursor.fetchone()
            return LinkStatus(row[0]) if row else LinkStatus.NOT_LINKED

    def remember(self, user_id: str, label: str, token: dict[str, Any]) -> None:
        """Keep a fresh grant's refresh token in the secrets backend, mark the link linked and drop what was cached for it."""
        if refresh_token := token.get("refresh_token"):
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
                    "INSERT INTO mcp_user_credentials (org_id, user_id, label, secret_ref) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (org_id, user_id, label) DO UPDATE SET secret_ref = EXCLUDED.secret_ref, "
                    "status = 'linked', updated_at = NOW()",
                    (org_id, user_id, label, ref),
                )
                conn.commit()
            self._forget(org_id, label, user_id)

    def unlink(self, user_id: str, label: str) -> bool:
        """Forget the user's credential. False when there was none."""
        self._forget(get_org_id_for_user(user_id), label, user_id)
        ref = self.secret_ref(user_id, label)
        if ref is None:
            return False
        get_secrets_backend().delete_secret(ref)
        with db_pool.get_user_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[MCP]")
            cursor.execute(
                "DELETE FROM mcp_user_credentials WHERE org_id = %s AND user_id = %s AND label = %s",
                (org_id, user_id, label),
            )
            conn.commit()
        return True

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
            get_org_id_for_user(user_id), user_id, server["label"], server["url"]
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
        if token := self._cached(key):
            return Resolution(LinkStatus.LINKED, token)
        ref = self.secret_ref(user_id, server["label"])
        if ref is None:
            return Resolution(LinkStatus.NOT_LINKED)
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
        self.remember(user_id, server["label"], grant)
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
                return self._listed(
                    self._key(user_id, server), server, token, ttl_seconds
                )
            case _:
                return None

    def as_app(
        self, user_id: str, server: dict[str, Any], *, ttl_seconds: int = 300
    ) -> dict[str, Any] | None:
        """The server with the Entra app's own token, for a run no person started.

        None when the token carries no app role, since the server would refuse it for
        every tool, or when Entra could not be asked.
        """
        key = CacheKey(
            get_org_id_for_user(user_id), None, server["label"], server["url"]
        )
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


user_tokens = UserTokens()
