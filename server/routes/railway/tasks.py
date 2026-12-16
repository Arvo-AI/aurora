"""Railway alerts: the webhook payload, and the task that ingests it.

Railway documents one payload shape and names few of its event types:

    {"type": "Deployment.failed", "details": {...}, "severity": "WARNING",
     "resource": {"workspace", "project", "environment", "service", "deployment"},
     "timestamp": "2025-11-21T23:48:42.311Z"}

so this parser reads the type's two halves and is deliberately tolerant about
the rest. What it does with them:

- a deployment that crashed or was killed for running out of memory opens an
  incident: something that was running stopped;
- a deployment that failed is kept and opens nothing: a failed build ships
  nothing, so what was running still is;
- a deployment that succeeded closes the open incidents for the same service
  in the same environment;
- a monitor (CPU, RAM) or volume alert opens an incident, and stays open until
  resolved in Aurora, because Railway documents no event for "recovered". One
  whose type says it is over ("resolved", "recovered", ...) or names a change to
  the resource itself ("created", "deleted", ...) is kept and opens nothing;
- a deployment event that does not name its service is never matched to
  another: a crash opens an incident of its own, and a success closes nothing;
- anything in an ephemeral (pull request) environment is kept and opens nothing.

Payload reference: https://docs.railway.com/guides/webhooks
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from celery_config import celery_app
from services.alert_sources.ingest import STATE_CLOSED, STATE_INFO, STATE_OPEN, AlertEvent, ingest, text as _text

logger = logging.getLogger(__name__)

PROVIDER = "railway"

_DEPLOYMENT_OPENS = frozenset({"crashed", "oom_killed", "oomkilled"})
_DEPLOYMENT_CLOSES = frozenset({"deployed", "succeeded", "success", "active"})
_ALERT_KINDS = ("monitor", "volume")
# Railway documents none of these for a monitor or a volume. If it sends one,
# it is the end of an alert or a change to the resource, not a new alert.
_NOT_AN_ALERT = frozenset({"resolved", "recovered", "cleared", "ok", "closed",
                           "created", "updated", "deleted", "removed", "completed"})
_SEVERITY = {"critical": "critical", "error": "high", "warning": "medium", "info": "low"}


def _named(resource: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = resource.get(key)
    return value if isinstance(value, dict) else {}


def _timestamp(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _delivery_key(payload: Dict[str, Any]) -> str:
    """Railway sends no delivery id, so a retried delivery is recognised by its content."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _deployment(action: str, scope: str, service: Dict[str, Any], service_name: str,
                payload: Dict[str, Any]) -> Tuple[str, str, str]:
    """(state, external id, title) of a deployment event.

    The id names the service, not the deployment: the deployment that succeeds
    is a different one from the deployment that crashed. An event that names no
    service is never matched to another.
    """
    external_id = f"deployment:{scope}"
    named = bool(_text(service.get("id")))
    if action in _DEPLOYMENT_OPENS:
        if not named:
            external_id = f"{external_id}:{_delivery_key(payload)[:16]}"
        return STATE_OPEN, external_id, f"Deployment {action}: {service_name}"
    if action in _DEPLOYMENT_CLOSES and named:
        return STATE_CLOSED, external_id, f"Deployment succeeded: {service_name}"
    return STATE_INFO, external_id, f"Deployment {action or 'event'}: {service_name}"


def _classify(event_type: str, scope: str, service: Dict[str, Any], service_name: str,
              payload: Dict[str, Any]) -> Tuple[str, str, str]:
    """(state, external id, title) for any event type."""
    kind, _, action = event_type.lower().partition(".")
    if kind == "deployment":
        return _deployment(action, scope, service, service_name, payload)
    if any(word in kind for word in _ALERT_KINDS):
        words = set(re.split(r"[^a-z]+", action))
        state = STATE_INFO if words & _NOT_AN_ALERT else STATE_OPEN
        external_id = f"{event_type}:{scope}:{_text(payload.get('timestamp'), 40)}"
        return state, external_id, f"Railway {kind} alert: {service_name}"
    return STATE_INFO, f"{event_type}:{scope}", f"Railway {event_type}: {service_name}"


def _severity(state: str, event_type: str, payload: Dict[str, Any]) -> str:
    # A crashed deployment is an outage whatever level Railway logs it at.
    if state == STATE_OPEN and event_type.lower().startswith("deployment."):
        return "high"
    return _SEVERITY.get(_text(payload.get("severity"), 20).lower(), "unknown")


def parse_event(payload: Any) -> Optional[AlertEvent]:
    """The payload as an AlertEvent, or None when it has no event type."""
    event_type = _text(payload.get("type"), 100) if isinstance(payload, dict) else ""
    if not event_type:
        return None
    resource = payload.get("resource") if isinstance(payload.get("resource"), dict) else {}
    project, environment, service = (_named(resource, key) for key in ("project", "environment", "service"))
    service_name = _text(service.get("name"), 255) or _text(project.get("name"), 255) or "unknown"
    scope = ":".join(_text(part.get("id"), 100) or "-" for part in (project, environment, service))
    occurred = _timestamp(payload.get("timestamp"))

    state, external_id, title = _classify(event_type, scope, service, service_name, payload)
    if state == STATE_OPEN and environment.get("isEphemeral") is True:
        state = STATE_INFO

    metadata = {
        "eventType": event_type,
        "projectId": _text(project.get("id"), 255) or None,
        "projectName": _text(project.get("name"), 255) or None,
        "environment": _text(environment.get("name"), 255) or None,
        "serviceId": _text(service.get("id"), 255) or None,
        "deploymentId": _text(_named(resource, "deployment").get("id"), 255) or None,
    }
    return AlertEvent(
        source=PROVIDER, external_id=external_id, dedupe_key=_delivery_key(payload), state=state,
        title=title, service=service_name, severity=_severity(state, event_type, payload),
        fired_at=occurred, closed_at=occurred if state == STATE_CLOSED else None,
        metadata={key: value for key, value in metadata.items() if value}, payload=payload,
    )


@celery_app.task(bind=True, max_retries=3, default_retry_delay=30, name="railway.process_event")
def process_railway_event(self, payload: Dict[str, Any], user_id: Optional[str] = None) -> Optional[str]:
    """Ingest one verified Railway webhook delivery."""
    if not user_id:
        return None
    event = parse_event(payload)
    if event is None:
        logger.info("[RAILWAY] Payload has no event type; ignored")
        return None
    try:
        return ingest(user_id, event)
    except Exception as exc:
        logger.exception("[RAILWAY] Failed to process an event")
        raise self.retry(exc=exc)
