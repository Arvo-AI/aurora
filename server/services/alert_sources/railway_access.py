"""The optional Railway access token: what lets an investigation look inside Railway.

Alerts need only the webhook secret. With an access token as well, the agent
can read a service's deployments, logs and metrics through Railway's API
(``chat/backend/agent/tools/railway_tool.py``), with a fixed set of read
queries and nothing else (``railway_api.py``).

Railway has three kinds of token and takes them in different headers, so the
kind is found when the token is saved: a project token is limited to one
environment of one project, and an account or workspace token reaches every
project its owner or workspace has. None of them is read-only.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from services.alert_sources import railway_api, token_access
from services.alert_sources.connection import Response, WebhookSource

logger = logging.getLogger(__name__)

_MAX_NAMES = 10
# Two of these fit in the 20 seconds the browser waits for a save.
_CHECK_TIMEOUT = 8
_STORED_KEYS = ("api_token", "token_kind", "project_id", "project", "environment", "workspaces")


def _name(value: Any) -> Optional[str]:
    name = value.get("name") if isinstance(value, dict) else None
    return name[:200] if isinstance(name, str) and name else None


def _identify(token: str) -> Optional[Dict[str, Any]]:
    """What kind of token Railway says *token* is and what it reaches, or None
    when Railway accepts it as neither kind."""
    data, _ = railway_api.ask(railway_api.PROJECT_TOKEN, token, "project", timeout=_CHECK_TIMEOUT)
    found = (data or {}).get("projectToken")
    if isinstance(found, dict) and isinstance(found.get("projectId"), str):
        return {
            "token_kind": "project",
            "project_id": found["projectId"][:100],
            "project": _name(found.get("project")),
            "environment": _name(found.get("environment")),
        }
    data, _ = railway_api.ask(railway_api.API_TOKEN, token, "account", timeout=_CHECK_TIMEOUT)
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
    except railway_api.Unreachable as exc:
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
    return state
