"""Google Cloud Monitoring alerts: the webhook payload, and the task that ingests it.

A notification channel of type Webhook posts one JSON document when an alerting
policy opens an incident and one when the incident closes. The two carry the
same ``incident_id`` and differ in ``state``, which is what lets Aurora close
the incident it opened.

Payload reference (schema version 1.2):
https://cloud.google.com/monitoring/support/notification-options#webhooks
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from celery_config import celery_app
from services.alert_sources.ingest import STATE_CLOSED, STATE_OPEN, AlertEvent, ingest, text as _text

logger = logging.getLogger(__name__)

PROVIDER = "gcpmonitoring"

_SEVERITY = {"critical": "critical", "error": "high", "warning": "medium"}
_MAX_LABELS = 20
# Resource labels that name the thing a person would call "the service".
_SERVICE_LABELS = ("service_name", "service", "container_name", "function_name", "job_name", "database_id",
                   "instance_id")


def _epoch(value: Any) -> Optional[datetime]:
    """started_at / ended_at are epoch seconds."""
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc) if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _labels(resource: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """The resource's labels, bounded: they are stored with the incident and shown to the agent."""
    labels = resource.get("labels")
    if not isinstance(labels, dict):
        return None
    return {_text(key, 100): _text(value, 255) for key, value in list(labels.items())[:_MAX_LABELS]} or None


def _service(incident: Dict[str, Any]) -> str:
    labels = (incident.get("resource") or {}).get("labels") if isinstance(incident.get("resource"), dict) else None
    labels = labels if isinstance(labels, dict) else {}
    for key in _SERVICE_LABELS:
        if _text(labels.get(key)):
            return _text(labels[key], 255)
    return _text(incident.get("resource_display_name") or incident.get("resource_name"), 255) or "unknown"


def _title(incident: Dict[str, Any]) -> str:
    """The policy and its condition, which a person wrote. ``documentation.subject``
    comes after them: Cloud Monitoring fills it in when the policy sets none,
    with the severity, the project and the resource's raw labels."""
    policy, condition = _text(incident.get("policy_name")), _text(incident.get("condition_name"))
    if policy and condition and condition != policy:
        return f"{policy}: {condition}"
    documentation = incident.get("documentation") if isinstance(incident.get("documentation"), dict) else {}
    return (policy or condition or _text(documentation.get("subject")) or _text(incident.get("summary"))
            or "Google Cloud Monitoring alert")


def parse_event(payload: Any) -> Optional[AlertEvent]:
    """The payload as an AlertEvent, or None when it is not an incident notification.

    Only ``open`` and ``closed`` are incident states. A test notification sent
    from the channel's settings says ``"version": "test"`` and is dropped: its
    incident is made up, and nothing would ever close it.
    """
    incident = payload.get("incident") if isinstance(payload, dict) else None
    if not isinstance(incident, dict) or _text(payload.get("version"), 20).lower() == "test":
        return None
    incident_id = _text(incident.get("incident_id"), 255)
    state = _text(incident.get("state"), 20).lower()
    if not incident_id or state not in (STATE_OPEN, STATE_CLOSED):
        return None

    resource = incident.get("resource") if isinstance(incident.get("resource"), dict) else {}
    metadata = {
        # Read by the audit-log step: an alert that names its project is
        # answered from that project alone.
        "gcp_project_id": _text(incident.get("scoping_project_id"), 255) or None,
        "incidentUrl": _text(incident.get("url"), 1000) or None,
        "policyName": _text(incident.get("policy_name")) or None,
        "conditionName": _text(incident.get("condition_name")) or None,
        "summary": _text(incident.get("summary"), 2000) or None,
        "resourceType": _text(resource.get("type"), 255) or None,
        "resourceLabels": _labels(resource),
        "observedValue": _text(incident.get("observed_value"), 255) or None,
        "thresholdValue": _text(incident.get("threshold_value"), 255) or None,
    }
    return AlertEvent(
        source=PROVIDER,
        external_id=incident_id,
        # One delivery per state: a retried "open" is the same delivery.
        dedupe_key=f"{incident_id}:{state}",
        state=state,
        title=_title(incident),
        service=_service(incident),
        severity=_SEVERITY.get(_text(incident.get("severity"), 20).lower(), "unknown"),
        fired_at=_epoch(incident.get("started_at")),
        closed_at=_epoch(incident.get("ended_at")) if state == STATE_CLOSED else None,
        metadata={key: value for key, value in metadata.items() if value},
        payload=payload,
    )


@celery_app.task(bind=True, max_retries=3, default_retry_delay=30, name="gcpmonitoring.process_alert")
def process_gcpmonitoring_alert(self, payload: Dict[str, Any], user_id: Optional[str] = None) -> Optional[str]:
    """Ingest one verified Google Cloud Monitoring notification."""
    if not user_id:
        return None
    event = parse_event(payload)
    if event is None:
        logger.info("[GCPMONITORING] Notification is not an incident open or close; ignored")
        return None
    try:
        return ingest(user_id, event)
    except Exception as exc:
        logger.exception("[GCPMONITORING] Failed to process a notification")
        raise self.retry(exc=exc)
