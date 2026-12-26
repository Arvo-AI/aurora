"""Rootly incidents: the webhook payload, and the task that ingests it.

Rootly sends one event for each step of an incident's life. ``incident.created``
opens an incident here; ``incident.resolved``, ``incident.closed``,
``incident.cancelled`` and ``incident.deleted`` all mean nobody is working on it
any more, and resolve it. ``incident.mitigated`` does not: the impact has
stopped, but the cause may still be there.

Payload reference: https://docs.rootly.com/configuration/event-payloads
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from celery_config import celery_app
from services.alert_sources.ingest import STATE_CLOSED, STATE_OPEN, AlertEvent, ingest, text as _text

logger = logging.getLogger(__name__)

PROVIDER = "rootly"

OPENING_EVENT = "incident.created"
# The event that ends an incident, and the field that says when it did.
_CLOSING_EVENTS = {
    "incident.resolved": "resolved_at",
    "incident.closed": "closed_at",
    "incident.cancelled": "cancelled_at",
    "incident.deleted": "deleted_at",
}
# Rootly's other kinds are not live problems: test, example, backfilled and
# scheduled (maintenance) incidents, and their sub-incidents.
_LIVE_KINDS = {"normal", "normal_sub"}
_OVER = {"resolved", "closed", "cancelled"}
_SEVERITIES = {"low", "medium", "high", "critical"}
_MAX_NAMES = 20
# Fields never kept: links that let their holder into (or host) the incident's
# call, and people's contact details. An investigation has no use for them.
# What people wrote is kept as written: an address in a title or a summary can
# be the service account that is failing.
_DROPPED_KEYS = ("meeting", "email", "phone")


def _moment(value: Any) -> Optional[datetime]:
    """An ISO 8601 time. One with no zone is taken as not given: it could be hours off."""
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return moment if moment and moment.tzinfo else None


def _fields(item: Any) -> Dict[str, Any]:
    """An object's fields: its own, or those under ``data.attributes``, as Rootly's API nests them."""
    item = item if isinstance(item, dict) else {}
    data = item.get("data") if isinstance(item.get("data"), dict) else item
    return data["attributes"] if isinstance(data.get("attributes"), dict) else item


def _names(value: Any) -> List[str]:
    """The names in a list of services, environments or teams, bounded."""
    items = value[:_MAX_NAMES] if isinstance(value, list) else []
    names = (_text(_fields(item).get("name"), 255) for item in items)
    return [name for name in names if name]


def _severity(incident: Dict[str, Any]) -> str:
    """A severity's name is the team's own ("SEV1"); its ``severity`` is Rootly's fixed scale."""
    level = _text(_fields(incident.get("severity")).get("severity"), 20).lower()
    return level if level in _SEVERITIES else "unknown"


def _metadata(incident: Dict[str, Any]) -> Dict[str, Any]:
    metadata = {
        "incidentUrl": _text(incident.get("url"), 1000),
        "incidentNumber": _text(incident.get("sequential_id"), 50),
        "summary": _text(incident.get("summary"), 2000),
        "severityName": _text(_fields(incident.get("severity")).get("name"), 255),
        "services": _names(incident.get("services")),
        "functionalities": _names(incident.get("functionalities")),
        "environments": _names(incident.get("environments")),
        "incidentTypes": _names(incident.get("incident_types")),
        "teams": _names(incident.get("groups")),
    }
    return {key: value for key, value in metadata.items() if value}


def _ended_at(event_type: str, incident: Dict[str, Any], issued_at: Optional[datetime]) -> Optional[datetime]:
    """When the incident ended.

    Rootly's times can be edited. A closing event resolves only an incident that
    began before it, so an end moved to before the start would leave the
    incident open for good; the time of the event itself is used then.
    """
    ended = _moment(incident.get(_CLOSING_EVENTS[event_type]))
    began = [moment for moment in (_moment(incident.get("started_at")), _moment(incident.get("created_at"))) if moment]
    return ended if ended and all(moment <= ended for moment in began) else issued_at


def _never_opens(incident: Dict[str, Any]) -> bool:
    """Whether the incident is one Aurora does not take: private, or not live.

    Everyone in the organization can read an incident in Aurora, and a private
    one in Rootly is limited to the people it names.
    """
    return bool(incident.get("private")) or (_text(incident.get("kind"), 50) or "normal") not in _LIVE_KINDS


def _without_dropped_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_dropped_keys(item) for key, item in value.items()
                if not any(word in key.lower() for word in _DROPPED_KEYS)}
    return [_without_dropped_keys(item) for item in value] if isinstance(value, list) else value


def to_keep(payload: Any) -> Optional[Dict[str, Any]]:
    """What the webhook passes on of a delivery: None when nothing will come of
    it, and for an incident Aurora does not take only what it takes to close it."""
    if parse_event(payload) is None:
        return None
    incident = payload["data"]
    if _never_opens(incident):
        kept = ("id", "private", "kind", "started_at", "created_at", *_CLOSING_EVENTS.values())
        payload = {"event": payload["event"], "data": {key: incident[key] for key in kept if key in incident}}
    return _without_dropped_keys(payload)


def _closing(event_type: str, incident_id: str, dedupe_key: str, issued_at: Optional[datetime],
             payload: Dict[str, Any]) -> AlertEvent:
    """An incident can be made private, or a test, after it opened here. It
    still has to close, and nothing it says now is kept."""
    incident = payload["data"]
    withheld = _never_opens(incident)
    return AlertEvent(
        source=PROVIDER, external_id=incident_id, dedupe_key=dedupe_key, state=STATE_CLOSED,
        title=(not withheld and _text(incident.get("title"))) or "Rootly incident",
        closed_at=_ended_at(event_type, incident, issued_at),
        payload={} if withheld else payload,
    )


def _opening(incident_id: str, dedupe_key: str, issued_at: Optional[datetime],
             payload: Dict[str, Any]) -> Optional[AlertEvent]:
    incident = payload["data"]
    # One already over was recorded after the fact: there is nothing left to investigate live.
    if _never_opens(incident) or _text(incident.get("status"), 50) in _OVER:
        return None
    metadata = _metadata(incident)
    affected = metadata.get("services") or metadata.get("functionalities") or ["unknown"]
    return AlertEvent(
        source=PROVIDER, external_id=incident_id, dedupe_key=dedupe_key, state=STATE_OPEN,
        title=_text(incident.get("title")) or "Rootly incident",
        service=affected[0], severity=_severity(incident),
        fired_at=_moment(incident.get("started_at")) or _moment(incident.get("created_at")) or issued_at,
        metadata=metadata, payload=payload,
    )


def parse_event(payload: Any) -> Optional[AlertEvent]:
    """The delivery as an AlertEvent, or None when it neither opens nor ends an incident."""
    event = payload.get("event") if isinstance(payload, dict) else None
    incident = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(event, dict) or not isinstance(incident, dict):
        return None
    event_type, incident_id = _text(event.get("type"), 100), _text(incident.get("id"), 255)
    if not incident_id:
        return None
    # A retry carries the same event id.
    dedupe_key = _text(event.get("id"), 255) or f"{incident_id}:{event_type}"
    issued_at = _moment(event.get("issued_at"))
    if event_type in _CLOSING_EVENTS:
        return _closing(event_type, incident_id, dedupe_key, issued_at, payload)
    if event_type == OPENING_EVENT:
        return _opening(incident_id, dedupe_key, issued_at, payload)
    return None


@celery_app.task(bind=True, max_retries=3, default_retry_delay=30, name="rootly.process_event")
def process_rootly_event(self, payload: Dict[str, Any], user_id: Optional[str] = None) -> Optional[str]:
    """Ingest one verified Rootly webhook delivery."""
    if not user_id:
        return None
    event = parse_event(payload)
    if event is None:
        logger.info("[ROOTLY] Event does not open or end a live incident; ignored")
        return None
    try:
        return ingest(user_id, event)
    except Exception as exc:
        logger.exception("[ROOTLY] Failed to process an event")
        raise self.retry(exc=exc)
