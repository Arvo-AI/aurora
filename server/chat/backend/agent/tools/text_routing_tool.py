"""The routing run's two text tools: see who can be texted, and text the people chosen.

They exist only inside the run that follows a finished investigation
(``utils.notifications.team_routing``), and only while that incident's text is
held for it (``utils.notifications.text_routing``). The incident comes from the
run's own trigger, never from the model: a run cannot text about another
incident, write the text itself, or text a number that is not on the list.
"""

import json
import logging
from typing import Any, List, Optional

from pydantic import BaseModel, Field

from services.memory import TEAM_ROUTING_SOURCE
from utils.notifications import text_routing

logger = logging.getLogger(__name__)

_ERR_NO_USER = "No user context available."
_ERR_NOT_ROUTING = "No text is waiting on this run."


class ListTextRecipientsArgs(BaseModel):
    """list_text_recipients takes no arguments."""


class TextIncidentReportArgs(BaseModel):
    people: List[str] = Field(
        description=(
            "The id of every person who gets the text, taken from list_text_recipients. "
            "An empty list texts nobody and records that choice."
        ),
    )


def routing_incident_id(state: Any) -> Optional[str]:
    """The incident whose text waits on this run, or None when this is not such a run."""
    trigger = getattr(state, "trigger_metadata", None) or {}
    if trigger.get("source") != TEAM_ROUTING_SOURCE:
        return None
    incident_id = trigger.get("incident_id")
    if not incident_id or not text_routing.is_parked(incident_id):
        return None
    return str(incident_id)


def _incident_id() -> Optional[str]:
    from utils.cloud.cloud_utils import get_state_context

    return routing_incident_id(get_state_context())


def list_text_recipients(user_id: str | None = None, **kwargs) -> str:
    """The people who can get the text about this incident. No phone numbers: a person is chosen by id."""
    if not user_id:
        return json.dumps({"error": _ERR_NO_USER})
    incident_id = _incident_id()
    if not incident_id:
        return json.dumps({"error": _ERR_NOT_ROUTING})
    try:
        people = text_routing.people_for(incident_id, user_id)
    except Exception as e:
        logger.exception("[TextRoutingTool] Could not list the people who can be texted")
        return json.dumps({"error": f"Could not list the people who can be texted: {type(e).__name__}"})
    if people is None:
        return json.dumps({"error": _ERR_NOT_ROUTING})
    return json.dumps({"status": "ok", "people": people, "total": len(people)})


def text_incident_report(people: Optional[List[str]] = None, user_id: str | None = None, **kwargs) -> str:
    """Text the finished investigation to the people chosen. Never raises: the run must be able to react."""
    if not user_id:
        return json.dumps({"error": _ERR_NO_USER})
    incident_id = _incident_id()
    if not incident_id:
        return json.dumps({"error": _ERR_NOT_ROUTING})
    if people is not None and not isinstance(people, list):
        return json.dumps({"error": "people must be a list of ids from list_text_recipients."})
    try:
        return json.dumps(text_routing.text_people(incident_id, people or []))
    except Exception as e:
        logger.exception("[TextRoutingTool] Could not send the text")
        return json.dumps({"error": f"Could not send the text: {type(e).__name__}"})
