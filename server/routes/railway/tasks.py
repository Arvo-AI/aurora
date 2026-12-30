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
- a monitor (CPU, RAM, ...) or volume alert that triggers opens an incident,
  and its "resolved" event closes it: both carry the monitor's and the
  resource's ids. One that names a change to the resource itself ("created",
  "deleted", ...) is kept and opens nothing;
- the sample Railway's Test Webhook button sends is kept and opens nothing:
  its environment id is "env-sample", where a real one is a UUID;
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
_DEPLOYMENT_WORDS = {"oom_killed": "ran out of memory", "oomkilled": "ran out of memory"}
_ALERT_KINDS = {"monitor": "Monitor", "volumealert": "Volume alert", "volume": "Volume alert"}
_ALERT_ENDS = frozenset({"resolved", "recovered", "cleared", "ok", "closed"})
# A change to the resource itself, not an alert about it.
_NOT_AN_ALERT = frozenset({"created", "updated", "deleted", "removed", "completed"})
_SAMPLE_ENVIRONMENT = "env-sample"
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
        return STATE_OPEN, external_id, f"Deployment {_DEPLOYMENT_WORDS.get(action, action)}: {service_name}"
    if action in _DEPLOYMENT_CLOSES and named:
        return STATE_CLOSED, external_id, f"Deployment succeeded: {service_name}"
    return STATE_INFO, external_id, f"Deployment {action or 'event'}: {service_name}"


def _alert(kind: str, action: str, scope: str, service_name: str,
           payload: Dict[str, Any]) -> Tuple[str, str, str]:
    """(state, external id, title) of a monitor or volume alert.

    Its triggered and resolved events carry the same monitor and resource ids,
    which is how the second finds the incident the first opened. Without them
    each event stands alone: a resolution then has nothing to close.
    """
    details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
    ids = [_text(details.get(key), 100) for key in ("monitorId", "resourceId")]
    words = set(re.split(r"[^a-z]+", action))
    ended = bool(words & _ALERT_ENDS)
    if any(ids):
        external_id = f"{kind}:{scope}:{':'.join(part or '-' for part in ids)}"
        state = STATE_CLOSED if ended else STATE_OPEN
    else:
        external_id = f"{kind}:{scope}:{_text(payload.get('timestamp'), 40)}"
        state = STATE_INFO if ended else STATE_OPEN
    if words & _NOT_AN_ALERT:
        state = STATE_INFO

    name = _text(details.get("monitorName"), 120) or _ALERT_KINDS[kind]
    measurement, threshold = (_text(details.get(key), 60) for key in ("measurement", "threshold"))
    reading = ", ".join(part for part in (measurement, threshold and f"threshold {threshold}") if part)
    title = f"{name} {'resolved' if ended else 'triggered'} on {service_name}"
    return state, external_id, f"{title} ({reading})" if reading else title


def _classify(event_type: str, scope: str, service: Dict[str, Any], service_name: str,
              payload: Dict[str, Any]) -> Tuple[str, str, str]:
    """(state, external id, title) for any event type."""
    kind, _, action = event_type.lower().partition(".")
    if kind == "deployment":
        return _deployment(action, scope, service, service_name, payload)
    if kind in _ALERT_KINDS:
        return _alert(kind, action, scope, service_name, payload)
    return STATE_INFO, f"{event_type}:{scope}", f"Railway {event_type}: {service_name}"


def _opens_nothing(environment: Dict[str, Any]) -> bool:
    """A pull request's environment, or the sample Railway's Test Webhook button sends."""
    return environment.get("isEphemeral") is True or _text(environment.get("id"), 100) == _SAMPLE_ENVIRONMENT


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
    if state == STATE_OPEN and _opens_nothing(environment):
        state = STATE_INFO

    metadata = {
        "eventType": event_type,
        "projectId": _text(project.get("id"), 255) or None,
        "projectName": _text(project.get("name"), 255) or None,
        "environment": _text(environment.get("name"), 255) or None,
        "serviceId": _text(service.get("id"), 255) or None,
        "deploymentId": _text(_named(resource, "deployment").get("id"), 255) or None,
    }
    # A deployment that names no service is not folded into another incident,
    # and its own incident gets a service no other alert names, so nothing is
    # folded into it either: the project's name would match a service of that name.
    unnamed_deployment = event_type.lower().startswith("deployment.") and not metadata["serviceId"]
    return AlertEvent(
        source=PROVIDER, external_id=external_id, dedupe_key=_delivery_key(payload), state=state,
        title=title, service=f"{service_name} (service not named)"[:255] if unnamed_deployment else service_name, severity=_severity(state, event_type, payload),
        fired_at=occurred, closed_at=occurred if state == STATE_CLOSED else None,
        metadata={key: value for key, value in metadata.items() if value}, payload=payload,
        correlate=not unnamed_deployment,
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
