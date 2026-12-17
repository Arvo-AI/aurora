"""The optional Vercel access token: what lets an investigation look inside Vercel.

Alerts need only the signing secret. With an access token as well, the agent
can read the project's logs, deployments and metrics through the Vercel CLI
(``cloud_exec``), which runs a fixed set of reads and nothing else
(``utils/security/vercel_cli_grammar.py``).

The token is kept in the same stored connection as the signing secret, under
its own keys. Saving or removing it rewrites the connection with the secret as
it was and leaves the "verified" mark alone, so it cannot disturb alerts.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

import requests

from services.alert_sources import connection
from services.alert_sources.connection import Response, WebhookSource

logger = logging.getLogger(__name__)

PROJECTS_URL = "https://api.vercel.com/v9/projects"
_MAX_TOKEN_LENGTH = 512
# A team slug or id (team_...). It goes on a command line as --scope.
_TEAM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
# The address bar of any team page: the slug is the first part of the path.
_TEAM_URL_RE = re.compile(r"^(?:https?://)?(?:www\.)?vercel\.com/(?:teams/)?([^/?#]*)", re.IGNORECASE)
# Any command the gate lets through; asked of the org's command policy.
_SAMPLE_READ = "vercel logs --project example --since 1h --json"


def _check(token: str, team: Optional[str]) -> Optional[Response]:
    """None when Vercel accepts *token* for listing projects, else the answer to give.

    Listing projects is what an investigation needs first, and it is answered
    for a token limited to one team or project, where the account endpoint is not.
    """
    params: Dict[str, Any] = {"limit": 1}
    if team:
        params["teamId" if team.startswith("team_") else "slug"] = team
    try:
        reply = requests.get(
            PROJECTS_URL, params=params, headers={"Authorization": f"Bearer {token}"}, timeout=10,
        )
    except requests.RequestException:
        logger.warning("[vercel] Could not reach Vercel to check an access token", exc_info=True)
        return {"error": "Could not reach Vercel to check the token. Try again."}, 503
    if reply.status_code == 200:
        return None
    if reply.status_code in (401, 403, 404):
        # No team is the likeliest cause: the page asks for a scoped token.
        checks = (
            f"Check that you copied the whole token, that it has not expired, and that its scope includes the team {team}."
            if team else
            "A token limited to a team or project needs the team entered here. "
            "Otherwise check that you copied the whole token and that it has not expired."
        )
        return {"error": f"Vercel rejected this token. {checks}"}, 400
    logger.warning("[vercel] Token check answered %s", reply.status_code)
    return {"error": "Vercel could not check the token just now. Try again."}, 503


def save(user_id: str, source: WebhookSource, access_token: Any, team: Any = None) -> Response:
    """Check the token with Vercel, then store it beside the signing secret."""
    token = access_token.strip() if isinstance(access_token, str) else ""
    if not token:
        return {"error": "Enter the access token."}, 400
    if len(token) > _MAX_TOKEN_LENGTH or not token.isascii() or not token.isprintable() or " " in token:
        return {"error": "That is not a Vercel access token: it is too long, or has spaces or other characters a token cannot have."}, 400
    # A pasted team URL is what the page's hint points at; its slug is what is meant.
    team = team.strip() if isinstance(team, str) else ""
    pasted = _TEAM_URL_RE.match(team)
    if pasted:
        team = pasted.group(1)
    if team and not _TEAM_RE.fullmatch(team):
        return {"error": (
            "Enter only the team slug (the my-team in vercel.com/my-team) or a team ID starting with team_."
        )}, 400
    refused = _check(token, team or None)
    if refused:
        return refused
    return _rewrite(user_id, source, {"api_token": token, "team": team or None})


def remove(user_id: str, source: WebhookSource) -> Response:
    return _rewrite(user_id, source, {"api_token": None, "team": None})


def _rewrite(user_id: str, source: WebhookSource, changes: Dict[str, Optional[str]]) -> Response:
    """Store the connection with *changes* applied and everything else as it was."""
    try:
        creds = dict(connection.stored(user_id, source) or {})
    except connection.StoreUnavailable:
        return connection.unavailable(source)
    for key, value in changes.items():
        if value is None:
            creds.pop(key, None)
        else:
            creds[key] = value
    if not creds:
        # Only a token was stored, and it is being removed: nothing is left to keep.
        return connection.disconnect(user_id, source)
    try:
        # Not connection._save: the signing secret is unchanged, so the
        # connection stays verified.
        connection._store(user_id, source, creds)
    except Exception:
        logger.exception("[vercel] Could not store the access token change")
        return {"error": "Failed to save the change"}, 500
    return {"success": True, "investigation": investigation(user_id, creds)}, 200


def investigation(user_id: str, creds: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Whether an investigation can look inside Vercel, for the setup page."""
    creds = creds or {}
    if not creds.get("api_token"):
        return {"ready": False}
    state: Dict[str, Any] = {"ready": True, "team": creds.get("team")}
    if _policy_blocks(user_id):
        state.update(ready=False, blockedByPolicy=True)
    return state


def _policy_blocks(user_id: str) -> bool:
    """Whether the org's command policy refuses the Vercel reads. An org whose
    allow list was set up before Vercel existed has no rule for them."""
    try:
        from utils.auth.command_policy import evaluate_command, invalidate_cache
        from utils.auth.stateless_auth import get_org_id_for_user

        org_id = get_org_id_for_user(user_id)
        if evaluate_command(org_id, _SAMPLE_READ).allowed:
            return False
        # Each server process caches the policy for a while. "Blocked" may be
        # from before an admin added the rule on this page, in another process:
        # read the rules again before saying so.
        invalidate_cache(org_id)
        return not evaluate_command(org_id, _SAMPLE_READ).allowed
    except Exception:
        logger.warning("[vercel] Could not read the command policy", exc_info=True)
        return False
