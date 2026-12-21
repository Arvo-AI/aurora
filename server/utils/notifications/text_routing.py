"""Who gets the text about a finished investigation.

Without a choice, every confirmed number in the organization gets it. With two
or more people to choose between, the choice goes to the routing run that
already decides which team channels hear about an incident
(``utils.notifications.team_routing``): it is shown the people who can be
texted and texts the ones the incident concerns.

The text is never lost to that run. The dispatcher parks it here, the run sends
it through ``text_people``, and when the run ends, never starts, or loses its
worker without a choice on record, ``finish`` sends it to everyone: what
happened before there was a choice.

The parked text and the record of who got it live in Redis for a few hours. If
Redis cannot hold the text it is not parked, and the dispatcher sends it to
everyone at once.
"""

import json
import logging
import uuid
from typing import Any, Dict, List, Optional

from utils.notifications import notified, text_recipients as store

logger = logging.getLogger(__name__)

_PARKED = "text-route:parked:%s"      # the text, the organization, and this round's id
_DECIDED = "text-route:decided:%s"    # the round a choice was made for
_SENT = "text-route:sent:%s:%s:%s"    # one text per number per round
_KEEP_SECONDS = 6 * 3600

# Slack is asked once per active channel and once per person without a known
# Slack identity. Past these, the rest is left out rather than waited for.
_MAX_CHANNELS = 40
_MEMBER_PAGES = 5
_MEMBER_PAGE_SIZE = 200


def park(org_id: str, incident_id: Any, body: str) -> bool:
    """Hold the incident's text for the routing run.

    False when there is nobody to choose between, or the text cannot be held:
    the caller then sends it to everyone, as before.
    """
    if not incident_id or len(store.org_people(org_id)) < 2:
        return False
    key = _PARKED % incident_id
    store.remember(key, json.dumps({"org_id": org_id, "body": body, "round": uuid.uuid4().hex}), _KEEP_SECONDS)
    return _parked(incident_id) is not None


def is_parked(incident_id: Any) -> bool:
    """Whether a text for this incident waits on the routing run."""
    return _parked(incident_id) is not None


def people_for(incident_id: Any, user_id: str) -> Optional[List[Dict[str, Any]]]:
    """The people who can get this incident's text, as the routing run sees them.

    Never their phone numbers: a person is chosen by ``id``. None when no text
    waits for the incident.
    """
    parked = _parked(incident_id)
    if not parked:
        return None
    people = store.org_people(parked["org_id"])
    channels = _slack_channels(user_id, people)
    return [
        {
            "id": person["user_id"],
            "name": person["name"],
            "email": person["email"],
            "role": person["role"],
            "github_login": person["github_login"],
            "slack_channels": channels.get(person["user_id"], []),
        }
        for person in people
    ]


def text_people(incident_id: Any, person_ids: List[str]) -> Dict[str, Any]:
    """Send the parked text to these people, each number once. An empty list records "nobody".

    Nothing is sent when an id is not on the list: the answer names the ids
    that are not, so the run can correct itself.
    """
    parked = _parked(incident_id)
    if not parked:
        return {"error": "No text is waiting for this incident."}
    people = {person["user_id"]: person for person in store.org_people(parked["org_id"])}
    wanted = list(dict.fromkeys(str(person_id) for person_id in person_ids or []))
    unknown = [person_id for person_id in wanted if person_id not in people]
    if unknown:
        return {
            "error": "Not on the list from list_text_recipients. Nothing was sent.",
            "unknown_ids": unknown,
        }
    chosen = [people[person_id] for person_id in wanted]
    # The choice is on record before the first send: a send that fails must not
    # turn "these three" into "everyone" when the run ends.
    store.remember(_DECIDED % incident_id, parked["round"], _KEEP_SECONDS)
    reached = _send(incident_id, parked, chosen)
    if reached:
        notified.add(parked["org_id"], str(incident_id),
                     {"via": "text", "kind": "cause", "people": [p["user_id"] for p in chosen], "by": "routing"})
    logger.info("[TextRouting] Incident %s: text to %d of %d people (%d numbers reached)",
                incident_id, len(chosen), len(people), reached)
    return {
        "status": "ok",
        "texted": [person["name"] or person["email"] for person in chosen],
        "numbers_reached": reached,
    }


def finish(incident_id: Any) -> None:
    """The routing run is over. A parked text nobody chose people for goes to everyone."""
    try:
        parked = _parked(incident_id)
        if not parked or store.recall(_DECIDED % incident_id) == parked["round"]:
            return
        store.remember(_DECIDED % incident_id, parked["round"], _KEEP_SECONDS)
        everyone = store.org_people(parked["org_id"])
        reached = _send(incident_id, parked, everyone)
        if reached:
            notified.add(parked["org_id"], str(incident_id),
                         {"via": "text", "kind": "cause", "people": [p["user_id"] for p in everyone], "by": "code"})
        logger.warning("[TextRouting] Incident %s: no choice was made, text to everyone (%d numbers reached)",
                       incident_id, reached)
    except Exception:
        logger.exception("[TextRouting] Could not finish the text for incident %s", incident_id)


def _parked(incident_id: Any) -> Optional[Dict[str, Any]]:
    if not incident_id:
        return None
    raw = store.recall(_PARKED % incident_id)
    if not raw:
        return None
    try:
        parked = json.loads(raw)
    except ValueError:
        return None
    return parked if isinstance(parked, dict) and parked.get("org_id") and parked.get("round") else None


def _send(incident_id: Any, parked: Dict[str, Any], people: List[Dict[str, Any]]) -> int:
    """Text the parked body to every number of *people* that has not had it this round."""
    phones = [
        phone for person in people for phone in person["phones"]
        if store.claim_once(_SENT % (incident_id, parked["round"], phone), _KEEP_SECONDS)
    ]
    if not phones:
        return 0
    from utils.notifications.dispatcher import send_text_to_numbers

    return send_text_to_numbers(phones, parked.get("body") or "")


def slack_channels_of(user_id: str, people: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """The same evidence for another choice of people (whose laptops are told)."""
    return _slack_channels(user_id, people)


def _slack_channels(user_id: str, people: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """The active Slack channels each person is in, by user id.

    This is how "the channel that owns this service" becomes "the people to
    text". Empty when Slack is not connected, or does not answer: the run then
    chooses on what else it knows.
    """
    try:
        from chat.backend.agent.tools.slack_tool import is_slack_connected

        if not people or not is_slack_connected(user_id):
            return {}
        from connectors.slack_connector.client import get_slack_client_for_user
        from services.channels import registry

        client = get_slack_client_for_user(user_id)
        channels = registry.get_connected_channels(user_id, "slack")[:_MAX_CHANNELS]
        if not client or not channels:
            return {}
        slack_ids = {person["user_id"]: _slack_id(client, person) for person in people}
        if not any(slack_ids.values()):
            return {}
        found: Dict[str, List[str]] = {}
        for channel in channels:
            members = _channel_members(client, channel["channel_id"])
            for person_id, slack_id in slack_ids.items():
                if slack_id and slack_id in members:
                    found.setdefault(person_id, []).append("#%s" % channel["channel_name"])
        return found
    except Exception:
        logger.warning("[TextRouting] Could not read Slack channel members", exc_info=True)
        return {}


def _slack_id(client: Any, person: Dict[str, Any]) -> Optional[str]:
    """A person's Slack id in the connected workspace: the one they signed in with, or the one their email has."""
    known = person.get("slack_user_id")
    if known and (not client.team_id or not person.get("slack_team_id") or person["slack_team_id"] == client.team_id):
        return known
    if not person.get("email"):
        return None
    try:
        result = client._make_request("GET", "users.lookupByEmail", {"email": person["email"]})
        return ((result or {}).get("user") or {}).get("id") or None
    except Exception:
        # Most often users_not_found: this person is not in the workspace.
        return None


def _channel_members(client: Any, channel_id: str) -> set:
    members: set = set()
    cursor = ""
    try:
        for _ in range(_MEMBER_PAGES):
            params = {"channel": channel_id, "limit": _MEMBER_PAGE_SIZE}
            if cursor:
                params["cursor"] = cursor
            result = client._make_request("GET", "conversations.members", params) or {}
            members.update(result.get("members") or [])
            cursor = (result.get("response_metadata") or {}).get("next_cursor") or ""
            if not cursor:
                break
    except Exception:
        logger.info("[TextRouting] Could not read the members of a Slack channel", exc_info=True)
    return members
