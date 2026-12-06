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
from typing import Any, Literal
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from connectors.mcp_connector.client import MCPAuthError, MCPConnectionError, probe
from connectors.mcp_connector.enums import GrantType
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
        match response.status_code, response.json():
            case 200, {"access_token": str()} as token:
                return token
            case status, body:
                # Entra's error code (AADSTS65001 is missing consent) is what an admin acts on.
                detail = str(body.get("error_description") or "").split("\r\n")[0][:240]
                raise EntraError(
                    f"Entra refused the token request ({body.get('error') or status}). {detail}".strip()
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
        raise EntraError("Entra returned an access token that is not a JWT.") from exc
    return claims.get("roles") or []


TOKEN_SKEW_SECONDS = 120


class UserTokens:
    """Each user's own Entra credential for each per-user server.

    The refresh token lives in the secrets backend, referenced from
    ``mcp_user_credentials``; access tokens and each user's tool list are cached
    in memory.
    """

    lock: threading.Lock
    access_tokens: dict[tuple[str | None, str], tuple[str, float]]
    tools: dict[tuple[str | None, str], tuple[list[dict[str, Any]], float]]
    """Keyed by (user_id, label); a user_id of None is the Entra app's own token."""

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

    def linked(self, user_id: str, label: str) -> bool:
        return self.secret_ref(user_id, label) is not None

    def remember(self, user_id: str, label: str, token: dict[str, Any]) -> None:
        """Keep a fresh grant: the refresh token in the secrets backend, the access token in memory."""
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
                    "ON CONFLICT (org_id, user_id, label) DO UPDATE SET secret_ref = EXCLUDED.secret_ref, updated_at = NOW()",
                    (org_id, user_id, label, ref),
                )
                conn.commit()
        with self.lock:
            self.access_tokens[user_id, label] = (
                token["access_token"],
                time.time() + float(token.get("expires_in", 3600)),
            )
            self.tools.pop((user_id, label), None)

    def unlink(self, user_id: str, label: str) -> bool:
        """Forget the user's credential. False when there was none."""
        with self.lock:
            self.access_tokens.pop((user_id, label), None)
            self.tools.pop((user_id, label), None)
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

    def _cached(self, key: tuple[str | None, str]) -> str | None:
        """A cached access token that stays valid for TOKEN_SKEW_SECONDS more, so it never lapses mid-call."""
        with self.lock:
            token, expires = self.access_tokens.get(key, ("", 0.0))
        return token if expires - TOKEN_SKEW_SECONDS > time.time() else None

    def _cache(self, key: tuple[str | None, str], grant: dict[str, Any]) -> None:
        with self.lock:
            self.access_tokens[key] = (
                grant["access_token"],
                time.time() + float(grant.get("expires_in", 3600)),
            )

    def access_token(self, user_id: str, server: dict[str, Any]) -> str | None:
        """A current access token for this user, or None when they have not linked or Entra refused."""
        if token := self._cached((user_id, server["label"])):
            return token
        ref = self.secret_ref(user_id, server["label"])
        if ref is None:
            return None
        refresh_token = get_secrets_backend().get_secret(ref)
        try:
            grant = EntraApp.model_validate(server["auth"]).grant(
                {"grant_type": "refresh_token", "refresh_token": refresh_token}
            )
        except EntraError as exc:
            logger.warning(
                "[MCP] Entra refresh failed for '%s': %s",
                sanitize(server["label"]),
                sanitize(exc),
            )
            return None
        self.remember(user_id, server["label"], grant)
        return grant["access_token"]

    def as_user(
        self, user_id: str, server: dict[str, Any], *, ttl_seconds: int = 300
    ) -> dict[str, Any] | None:
        """The server with this user's bearer token and the tools it lists for them.

        ttl_seconds: how long a user's tool list is reused, so a server redeploy shows within minutes.
        """
        token = self.access_token(user_id, server)
        if token is None:
            return None
        return self._listed((user_id, server["label"]), server, token, ttl_seconds)

    def as_app(
        self, server: dict[str, Any], *, ttl_seconds: int = 300
    ) -> dict[str, Any] | None:
        """The server with the Entra app's own token, for a run no person started.

        None when the token carries no app role, since the server would refuse it for
        every tool, or when Entra could not be asked.
        """
        key = (None, server["label"])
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
        key: tuple[str | None, str],
        server: dict[str, Any],
        token: str,
        ttl_seconds: int,
    ) -> dict[str, Any] | None:
        """The server with this token and its tool list, or None when it cannot be listed."""
        auth = {"type": "bearer", "token": token}
        with self.lock:
            tools, expires = self.tools.get(key, ([], 0.0))
        if expires <= time.time():
            # Callers are sync and may already be inside an event loop.
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                listing = pool.submit(
                    asyncio.run,
                    probe(server["url"], auth, server.get("transport", "auto")),
                )
            try:
                tools, _ = listing.result()
            except (ValueError, MCPAuthError, MCPConnectionError) as exc:
                # One unreachable server must not take the others out of the listing.
                logger.warning(
                    "[MCP] Listing tools for '%s' failed: %s",
                    sanitize(server["label"]),
                    sanitize(exc),
                )
                return None
            with self.lock:
                self.tools[key] = (tools, time.time() + ttl_seconds)
        return {**server, "auth": auth, "tools": tools}


user_tokens = UserTokens()
