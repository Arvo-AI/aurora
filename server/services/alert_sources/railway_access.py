"""The optional Railway access token: what lets an investigation look inside Railway.

Alerts need only the webhook secret. With an access token as well, the agent
can read a service's logs, deployments and metrics through the Railway CLI
(``cloud_exec``), which runs a fixed set of reads and nothing else
(``utils/security/railway_cli_grammar.py``).

Railway has three kinds of token and the CLI takes them in different
variables, so the kind is found when the token is saved: a project token is
limited to one environment of one project, and an account or workspace token
reaches every project its owner or workspace has. None of them is read-only.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import requests

from services.alert_sources import token_access
from services.alert_sources.connection import Response, WebhookSource

logger = logging.getLogger(__name__)

GRAPHQL_URL = "https://backboard.railway.com/graphql/v2"
# Any command the gate lets through; asked of the org's command policy.
_SAMPLE_READ = "railway logs --service example --lines 100 --json"

_PROJECT_TOKEN_QUERY = "query { projectToken { projectId project { name } environment { name } } }"
# Answered for an account token and for a workspace token alike.
_API_TOKEN_QUERY = "query { apiToken { workspaces { name } } }"
_MAX_NAMES = 10
_STORED_KEYS = ("api_token", "token_kind", "project_id", "project", "environment", "workspaces")


class _Unreachable(Exception):
    """Railway did not give an answer about the token either way."""


def _ask(query: str, headers: Dict[str, str]) -> Optional[Dict[str, Any]]:
    """The ``data`` of Railway's answer, or None when it refuses the token.

    Railway answers a token it does not accept with HTTP 200 and an error in
    the body, so anything else that is not data means it could not be asked.
    """
    try:
        # No redirects: the token is in a header, and goes to this host only.
        reply = requests.post(
            GRAPHQL_URL, json={"query": query}, headers=headers, timeout=10, allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise _Unreachable("request failed") from exc
    if reply.status_code != 200:
        raise _Unreachable(f"HTTP {reply.status_code}")
    try:
        body = reply.json()
    except ValueError as exc:
        raise _Unreachable("not JSON") from exc
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else None


def _name(value: Any) -> Optional[str]:
    name = value.get("name") if isinstance(value, dict) else None
    return name[:200] if isinstance(name, str) and name else None


def _identify(token: str) -> Optional[Dict[str, Any]]:
    """What kind of token Railway says *token* is and what it reaches, or None
    when Railway accepts it as neither kind."""
    data = _ask(_PROJECT_TOKEN_QUERY, {"Project-Access-Token": token})
    found = (data or {}).get("projectToken")
    if isinstance(found, dict) and isinstance(found.get("projectId"), str):
        return {
            "token_kind": "project",
            "project_id": found["projectId"][:100],
            "project": _name(found.get("project")),
            "environment": _name(found.get("environment")),
        }
    data = _ask(_API_TOKEN_QUERY, {"Authorization": f"Bearer {token}"})
    found = (data or {}).get("apiToken")
    if isinstance(found, dict):
        workspaces = found.get("workspaces") if isinstance(found.get("workspaces"), list) else []
        names: List[str] = [n for n in map(_name, workspaces) if n]
        return {"token_kind": "account", "workspaces": names[:_MAX_NAMES]}
    return None


def save(user_id: str, source: WebhookSource, access_token: Any) -> Response:
    """Check the token with Railway, then store it beside the webhook secret."""
    token, refused = token_access.clean_token(access_token, source)
    if refused:
        return refused
    try:
        found = _identify(token)
    except _Unreachable as exc:
        logger.warning("[railway] Could not check an access token: %s", exc)
        return {"error": "Could not reach Railway to check the token. Try again."}, 503
    if found is None:
        return {"error": (
            "Railway rejected this token. Check that you copied the whole token and that it has not been deleted."
        )}, 400
    # Every key, so nothing of an earlier token of the other kind is left.
    changes: Dict[str, Any] = dict.fromkeys(_STORED_KEYS)
    changes.update(found, api_token=token)
    return token_access.rewrite(user_id, source, changes, investigation)


def remove(user_id: str, source: WebhookSource) -> Response:
    return token_access.rewrite(user_id, source, dict.fromkeys(_STORED_KEYS), investigation)


def investigation(user_id: str, creds: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Whether an investigation can look inside Railway, for the setup page.
    What the token reaches is shown; the token is not."""
    creds = creds or {}
    if not creds.get("api_token"):
        return {"ready": False}
    state: Dict[str, Any] = {"ready": True, "kind": creds.get("token_kind") or "account"}
    for key in ("project", "environment", "workspaces"):
        if creds.get(key):
            state[key] = creds[key]
    if token_access.policy_blocks(user_id, _SAMPLE_READ):
        state.update(ready=False, blockedByPolicy=True)
    return state
