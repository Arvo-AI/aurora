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
                **form,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "scope": self.scopes,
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


class UserTokens:
    """Each user's own Entra credential for each per-user server.

    The refresh token lives in the secrets backend, referenced from
    ``mcp_user_credentials``; access tokens and each user's tool list are cached
    in memory.
    """

    lock: threading.Lock
    access_tokens: dict[tuple[str, str], tuple[str, float]]
    tools: dict[tuple[str, str], tuple[list[dict[str, Any]], float]]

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

    def access_token(
        self, user_id: str, server: dict[str, Any], *, skew_seconds: int = 120
    ) -> str | None:
        """A current access token for this user, or None when they have not linked or Entra refused.

        skew_seconds: refresh this long before expiry, so a token never lapses mid-call.
        """
        with self.lock:
            token, expires = self.access_tokens.get(
                (user_id, server["label"]), ("", 0.0)
            )
        if expires - skew_seconds > time.time():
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
        auth = {"type": "bearer", "token": token}
        with self.lock:
            tools, expires = self.tools.get((user_id, server["label"]), ([], 0.0))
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
                self.tools[user_id, server["label"]] = (
                    tools,
                    time.time() + ttl_seconds,
                )
        return {**server, "auth": auth, "tools": tools}


user_tokens = UserTokens()
