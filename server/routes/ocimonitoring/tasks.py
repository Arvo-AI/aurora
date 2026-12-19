"""Oracle Cloud alarms and events: the delivered message, and the tasks that act on it.

Oracle Notifications delivers what a topic receives, as JSON:

- A Monitoring alarm message. ``type`` says what changed: ``OK_TO_FIRING``
  opens a problem, ``FIRING_TO_OK`` and ``RESET`` end it, ``REPEAT`` says it
  is still firing. ``dedupeKey`` names the alarm and stays the same in every
  episode, so a delivery is told apart by the time of its transition.
- An Events service event (CloudEvents 0.1): ``eventType``, ``eventTime``,
  ``eventID`` and ``data`` about the resource. An event names something that
  happened and nothing ends it, so its incident stays open until someone
  resolves it in Aurora.

Field names were checked against deliveries from a real tenancy.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from celery_config import celery_app
from services.alert_sources.ingest import (
    STATE_CLOSED, STATE_INFO, STATE_OPEN, AlertEvent, ingest, text as _text,
)

logger = logging.getLogger(__name__)

PROVIDER = "ocimonitoring"

_SEVERITY = {"critical": "critical", "error": "high", "warning": "medium", "info": "low"}
_OPENS = {"OK_TO_FIRING"}
_CLOSES = {"FIRING_TO_OK", "RESET"}
_MAX_ITEMS = 20

# What Aurora may open to confirm a subscription: Notifications' own API,
# `https://cell<N>.notification.<region>.oci.oraclecloud.com/20181201/subscriptions/<ocid>/confirmation`.
_CONFIRM_HOST = re.compile(r"cell\d{1,3}\.notification\.[a-z]{2,3}(?:-[a-z]+){1,3}-\d{1,2}\.oci\.oraclecloud\.com")
_CONFIRM_PATH = re.compile(r"/20181201/subscriptions/ocid1\.onssubscription\.[a-z0-9._-]{1,200}/confirmation")


def confirmation_target(url: Any) -> Optional[str]:
    """*url* when it is a subscription confirmation URL of Oracle Notifications, else None."""
    if not isinstance(url, str) or len(url) > 2000:
        return None
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.port is not None or parts.username or parts.password
            or not _CONFIRM_HOST.fullmatch(parts.hostname or "") or not _CONFIRM_PATH.fullmatch(parts.path)):
        return None
    return url


def open_confirmation(url: Any) -> Optional[int]:
    """Open *url* when it is Oracle's confirmation link: its status code, or None when not opened."""
    import requests

    target = confirmation_target(url)
    if not target:
        logger.warning("[OCIMONITORING] Confirmation URL is not Oracle Notifications'; not opened")
        return None
    status = requests.get(target, timeout=10, allow_redirects=False).status_code
    logger.info("[OCIMONITORING] Subscription confirmation answered %s", status)
    return status


@celery_app.task(bind=True, max_retries=3, default_retry_delay=30, name="ocimonitoring.confirm_subscription")
def confirm_subscription(self, url: Any) -> bool:
    """Open a new subscription's confirmation URL, so Notifications starts delivering."""
    import requests

    try:
        status = open_confirmation(url)
    except requests.RequestException as exc:
        raise self.retry(exc=exc)
    if status is not None and status >= 500:
        raise self.retry(exc=RuntimeError("confirmation answered %s" % status))
    return status is not None and status < 300


def _moment(value: Any) -> Optional[datetime]:
    """An ISO 8601 time or epoch milliseconds, as an aware datetime."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    raw = _text(value, 64)
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _bounded(value: Any, depth: int = 0) -> Any:
    """*value* cut to a size worth storing with an incident and showing the agent."""
    if isinstance(value, dict):
        return {_text(k, 100): _bounded(v, depth + 1) for k, v in list(value.items())[:_MAX_ITEMS]} if depth < 3 else None
    if isinstance(value, list):
        return [_bounded(v, depth + 1) for v in value[:_MAX_ITEMS]] if depth < 3 else None
    return _text(value, 500) if isinstance(value, str) else value


def _first(items: Any) -> Dict[str, Any]:
    return items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}


def _dimensions(meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    found = meta.get("dimensions")
    return [d for d in found if isinstance(d, dict)][:_MAX_ITEMS] if isinstance(found, list) else []


def _alarm_service(dimensions: List[Dict[str, Any]], title: str) -> str:
    for key in ("resourceDisplayName", "resourceName", "service", "serviceName"):
        for dims in dimensions:
            if _text(dims.get(key)):
                return _text(dims[key], 255)
    return title[:255] or "unknown"


def parse_alarm(payload: Dict[str, Any]) -> Optional[AlertEvent]:
    """An alarm message as an AlertEvent, or None when it is not one.

    A ``REPEAT`` is None: it does not say when its episode began, so it cannot
    be told from the start of a new one, and the episode's ``OK_TO_FIRING`` has
    already opened the incident (Notifications retries a failed delivery).
    """
    kind = _text(payload.get("type"), 40).upper()
    dedupe = _text(payload.get("dedupeKey"), 255)
    if not dedupe or kind not in _OPENS | _CLOSES:
        return None
    meta = _first(payload.get("alarmMetaData"))
    dimensions = _dimensions(meta)
    title = _text(payload.get("title"), 500) or "Oracle Cloud alarm"
    state = STATE_CLOSED if kind in _CLOSES else STATE_OPEN
    at = _moment(payload.get("timestampEpochMillis")) or _moment(payload.get("timestamp"))
    when = at.isoformat() if at else "-"
    metadata = {
        "alarmId": _text(meta.get("id"), 255) or None,
        "alarmUrl": _text(meta.get("alarmUrl"), 1000) or None,
        "alarmSummary": _text(meta.get("alarmSummary"), 2000) or None,
        "body": _text(payload.get("body"), 2000) or None,
        "namespace": _text(meta.get("namespace"), 255) or None,
        "query": _text(meta.get("query"), 1000) or None,
        "metricValues": _bounded(meta.get("metricValues")) or None,
        "dimensions": _bounded(dimensions) or None,
        "alarmType": kind,
    }
    return AlertEvent(
        source=PROVIDER,
        external_id=dedupe,
        # The alarm's next episode has the same dedupeKey: the transition's time
        # makes each episode's opening and closing deliveries separate.
        dedupe_key=f"{dedupe}:{state}:{when}",
        state=state,
        title=title,
        service=_alarm_service(dimensions, title),
        severity=_SEVERITY.get(_text(payload.get("severity") or meta.get("severity"), 20).lower(), "unknown"),
        fired_at=at if state == STATE_OPEN else None,
        closed_at=at if state == STATE_CLOSED else None,
        metadata={key: value for key, value in metadata.items() if value},
        payload=payload,
    )


def _event_severity(event_type: str) -> str:
    last = event_type.rsplit(".", 1)[-1].lower()
    return _SEVERITY.get({"information": "info"}.get(last, last), "unknown")


def parse_event(payload: Dict[str, Any]) -> Optional[AlertEvent]:
    """An Events service event as an AlertEvent, or None when it is not one."""
    event_type, event_id = _text(payload.get("eventType"), 255), _text(payload.get("eventID"), 255)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else None
    if not event_type or not event_id or data is None:
        return None
    details = data.get("additionalDetails") if isinstance(data.get("additionalDetails"), dict) else {}
    resource = _text(data.get("resourceName"), 255)
    what = (_text(details.get("eventName"), 255) or _text(details.get("description"), 255)
            or event_type.removeprefix("com.oraclecloud."))
    metadata = {
        "eventType": event_type,
        "eventSource": _text(payload.get("source"), 255) or None,
        "compartmentId": _text(data.get("compartmentId"), 255) or None,
        "compartmentName": _text(data.get("compartmentName"), 255) or None,
        "resourceId": _text(data.get("resourceId"), 500) or None,
        "resourceName": resource or None,
        "availabilityDomain": _text(data.get("availabilityDomain"), 100) or None,
        "additionalDetails": _bounded(details) or None,
    }
    return AlertEvent(
        source=PROVIDER,
        external_id=event_id,
        dedupe_key=event_id,
        # An informational event is kept for an investigation to read; it opens nothing.
        state=STATE_INFO if event_type.lower().endswith(".information") else STATE_OPEN,
        title=f"{what}: {resource}" if resource else what,
        service=resource or _text(data.get("compartmentName"), 255) or "unknown",
        severity=_event_severity(event_type),
        fired_at=_moment(payload.get("eventTime")),
        metadata={key: value for key, value in metadata.items() if value},
        payload=payload,
    )


def parse_delivery(payload: Any) -> Optional[AlertEvent]:
    """The delivery as an AlertEvent: an alarm message or an event. None for anything else."""
    if not isinstance(payload, dict):
        return None
    if "dedupeKey" in payload:
        return parse_alarm(payload)
    if "eventType" in payload:
        return parse_event(payload)
    return None


@celery_app.task(bind=True, max_retries=3, default_retry_delay=30, name="ocimonitoring.process_alert")
def process_ocimonitoring_alert(self, payload: Dict[str, Any], user_id: Optional[str] = None) -> Optional[str]:
    """Ingest one verified delivery from Oracle Notifications."""
    if not user_id:
        return None
    event = parse_delivery(payload)
    if event is None:
        logger.info("[OCIMONITORING] Delivery is not an alarm or an event; ignored")
        return None
    try:
        return ingest(user_id, event)
    except Exception as exc:
        logger.exception("[OCIMONITORING] Failed to process a delivery")
        raise self.retry(exc=exc)
