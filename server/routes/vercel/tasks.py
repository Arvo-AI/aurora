"""Vercel alerts: the webhook payload, and the task that ingests it.

Vercel sends ``alerts.triggered`` when one of its monitors finds an anomaly.
It sends nothing when the anomaly ends, so an incident opened here stays open
until someone resolves it in Aurora.

``deployment.error`` is kept without opening an incident: a failed build ships
nothing, so production is as it was, but the record is evidence when a later
alert is investigated.

Payload reference: https://vercel.com/docs/webhooks/webhooks-api
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from celery_config import celery_app
from services.alert_sources.ingest import STATE_INFO, STATE_OPEN, AlertEvent, ingest, text as _text

logger = logging.getLogger(__name__)

PROVIDER = "vercel"

ALERT_EVENT = "alerts.triggered"
DEPLOYMENT_ERROR_EVENT = "deployment.error"
_MAX_ALERTS_READ = 50
_SEVERITIES = {"low", "medium", "high", "critical"}


def _millis(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc) if value else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _distinct(alerts: list, key: str) -> Optional[list]:
    """Each value of *key* once, bounded: a delivery can list any number of alerts."""
    values = dict.fromkeys(_text(alert.get(key), 100) for alert in alerts[:_MAX_ALERTS_READ])
    values.pop("", None)
    return list(values) or None


def _alert_event(delivery_id: str, body: Dict[str, Any], payload: Dict[str, Any]) -> AlertEvent:
    listed = body.get("alerts") if isinstance(body.get("alerts"), list) else []
    alerts = [alert for alert in listed if isinstance(alert, dict)]
    first = alerts[0] if alerts else {}
    project = _text(body.get("projectSlug"), 255) or _text(body.get("projectId"), 255) or "unknown"
    title = _text(first.get("title")) or "Vercel alert"
    if len(alerts) > 1:
        title = f"{title} (+{len(alerts) - 1} more)"
    if project != "unknown":
        title = f"{title} on {project}"
    group, alert_id, started = (_text(body.get("groupId"), 255), _text(first.get("alertId"), 100),
                                _text(body.get("startedAt"), 20))
    # Vercel groups related alerts; without a group the first alert names the problem.
    external_id = group or ":".join(filter(None, (_text(body.get("projectId"), 100), alert_id, started))) or delivery_id
    # Vercel delivers an alert when it fires and again, under a new delivery
    # id, when its own investigation of it finishes. The group, the alert and
    # its start are the same on both, so they are what make a delivery a
    # repeat; the delivery id would open a second incident.
    occurrence = ":".join(filter(None, (group, alert_id, started)))
    links = body.get("links") if isinstance(body.get("links"), dict) else {}
    metadata = {
        "projectId": _text(body.get("projectId"), 255) or None,
        "projectSlug": _text(body.get("projectSlug"), 255) or None,
        "teamSlug": _text(body.get("teamSlug"), 255) or None,
        "incidentUrl": _text(links.get("observability"), 1000) or None,
        "metrics": _distinct(alerts, "metric"),
        "alertTypes": _distinct(alerts, "type"),
    }
    severity = _text(body.get("severity"), 20).lower()
    return AlertEvent(
        source=PROVIDER, external_id=external_id, dedupe_key=f"alert:{occurrence}" if occurrence else delivery_id or external_id,
        state=STATE_OPEN,
        title=title, service=project, severity=severity if severity in _SEVERITIES else "unknown",
        fired_at=_millis(body.get("startedAt")),
        metadata={key: value for key, value in metadata.items() if value}, payload=payload,
    )


def _deployment_error_event(delivery_id: str, body: Dict[str, Any], payload: Dict[str, Any]) -> Optional[AlertEvent]:
    deployment = body.get("deployment") if isinstance(body.get("deployment"), dict) else {}
    deployment_id = _text(deployment.get("id"), 255)
    if not deployment_id:
        return None
    name = _text(deployment.get("name"), 255) or "unknown"
    return AlertEvent(
        source=PROVIDER, external_id=f"deployment:{deployment_id}", dedupe_key=delivery_id or f"deployment:{deployment_id}",
        state=STATE_INFO, title=f"Deployment failed: {name}", service=name, severity="low",
        fired_at=_millis(payload.get("createdAt")), payload=payload,
    )


def parse_event(payload: Any) -> Optional[AlertEvent]:
    """The delivery as an AlertEvent, or None for an event type Aurora does not keep."""
    if not isinstance(payload, dict) or not isinstance(payload.get("payload"), dict):
        return None
    delivery_id = _text(payload.get("id"), 255)
    event_type = _text(payload.get("type"), 100)
    if event_type == ALERT_EVENT:
        return _alert_event(delivery_id, payload["payload"], payload)
    if event_type == DEPLOYMENT_ERROR_EVENT:
        return _deployment_error_event(delivery_id, payload["payload"], payload)
    return None


@celery_app.task(bind=True, max_retries=3, default_retry_delay=30, name="vercel.process_event")
def process_vercel_event(self, payload: Dict[str, Any], user_id: Optional[str] = None) -> Optional[str]:
    """Ingest one verified Vercel webhook delivery."""
    if not user_id:
        return None
    event = parse_event(payload)
    if event is None:
        logger.info("[VERCEL] Event type is not one Aurora keeps; ignored")
        return None
    try:
        return ingest(user_id, event)
    except Exception as exc:
        logger.exception("[VERCEL] Failed to process an event")
        raise self.retry(exc=exc)
