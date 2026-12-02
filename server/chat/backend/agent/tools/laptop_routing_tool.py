"""The routing run's two laptop tools: see whose laptops can be told, and name the people chosen.

They exist only inside the run that follows a finished investigation
(``utils.notifications.team_routing``), and only while that incident's finding
is held for it (``services.laptop.finding_routes``). The incident comes from
the run's own trigger, never from the model: a run cannot route another
incident's finding, write the finding itself, or name someone who is not on
the list.
"""

import json
import logging
from typing import Any, List, Optional

from pydantic import BaseModel, Field

from services.laptop import finding_routes
from services.memory import TEAM_ROUTING_SOURCE

logger = logging.getLogger(__name__)

_ERR_NO_USER = "No user context available."
_ERR_NOT_ROUTING = "No finding is waiting on this run."


class ListLaptopRecipientsArgs(BaseModel):
    """list_laptop_recipients takes no arguments."""


class SendLaptopFindingArgs(BaseModel):
    people: List[str] = Field(
        description=(
            "The id of every person whose laptop is told, taken from list_laptop_recipients. "
            "An empty list tells nobody's laptop and records that choice."
        ),
    )


def routing_incident_id(state: Any, user_id: Optional[str]) -> Optional[str]:
    """The incident whose finding waits on this run, or None when this is not such a run."""
    trigger = getattr(state, "trigger_metadata", None) or {}
    if trigger.get("source") != TEAM_ROUTING_SOURCE:
        return None
    incident_id = trigger.get("incident_id")
    if not incident_id or not user_id or not finding_routes.is_open(user_id, incident_id):
        return None
    return str(incident_id)


def _incident_id(user_id: str) -> Optional[str]:
    from utils.cloud.cloud_utils import get_state_context

    return routing_incident_id(get_state_context(), user_id)


def list_laptop_recipients(user_id: str | None = None, **kwargs) -> str:
    """The people whose laptops can be told about this incident. A person is chosen by id."""
    if not user_id:
        return json.dumps({"error": _ERR_NO_USER})
    incident_id = _incident_id(user_id)
    if not incident_id:
        return json.dumps({"error": _ERR_NOT_ROUTING})
    try:
        people = finding_routes.people_for(incident_id, user_id)
    except Exception as e:
        logger.exception("[LaptopRoutingTool] Could not list the people who have a laptop")
        return json.dumps({"error": f"Could not list the people who have a laptop: {type(e).__name__}"})
    if people is None:
        return json.dumps({"error": _ERR_NOT_ROUTING})
    return json.dumps({"status": "ok", "people": people, "total": len(people)})


def send_laptop_finding(people: Optional[List[str]] = None, user_id: str | None = None, **kwargs) -> str:
    """Settle whose laptops are told about the finished investigation. Never raises: the run must be able to react."""
    if not user_id:
        return json.dumps({"error": _ERR_NO_USER})
    incident_id = _incident_id(user_id)
    if not incident_id:
        return json.dumps({"error": _ERR_NOT_ROUTING})
    if people is not None and not isinstance(people, list):
        return json.dumps({"error": "people must be a list of ids from list_laptop_recipients."})
    try:
        return json.dumps(finding_routes.choose(incident_id, user_id, people or []))
    except Exception as e:
        logger.exception("[LaptopRoutingTool] Could not settle the finding")
        return json.dumps({"error": f"Could not settle the finding: {type(e).__name__}"})
