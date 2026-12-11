"""The Slack channel incident.io opens for one incident.

People work the incident there, so that is where Aurora says it is investigating
and where the finished RCA goes: a channel message, pinned, not a thread reply.
"""
import logging
from typing import Any, Dict, Optional

from connectors.slack_connector.client import SlackAPIError
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)
_LOG = "[IncidentChannel]"
RCA_EVENT = "aurora_rca_reply"
# Slack refuses these for good: a pin is a convenience, never worth a retry.
_PIN_GIVE_UP = {"missing_scope", "already_pinned", "not_pinnable", "permission_denied", "too_many_pins"}


def _from_incidentio(user_id: str, meta: Dict[str, Any]) -> Optional[str]:
    """Ask incident.io. The channel is created after the incident, so the webhook
    that started the RCA often has no channel yet; an alert has one only once it
    is attached to an incident."""
    from routes.incidentio.incidentio_client import IncidentioClient
    from utils.auth.token_management import get_token_data

    object_id = meta.get("incidentId")
    api_key = (get_token_data(user_id, "incidentio") or {}).get("api_key")
    if not object_id or not api_key:
        return None
    client = IncidentioClient(api_key)
    if str(meta.get("event_type", "")).startswith(("public_alert.", "private_alert.")):
        from utils.notifications.incidentio_notification_service import _attached_incident
        object_id = _attached_incident(client, str(object_id))
        if not object_id:
            return None
    incident = (client.get_incident(str(object_id)) or {}).get("incident") or {}
    return incident.get("slack_channel_id") or None


def resolve(user_id: str, data: Dict[str, Any]) -> Optional[str]:
    """The incident's own Slack channel id, or None. Remembered on the incident row
    once known, so a later invitation to that channel can be tied back to it."""
    if data.get("source_type") != "incidentio":
        return None
    if data.get("slack_incident_channel"):
        return data["slack_incident_channel"]
    meta = data.get("alert_metadata") or {}
    channel = meta.get("slackChannelId")
    if not channel:
        try:
            channel = _from_incidentio(user_id, meta)
        except Exception:
            logger.warning("%s Could not read the Slack channel of %s from incident.io",
                           _LOG, data.get("incident_id"), exc_info=True)
            return None
    if not channel:
        return None
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        if org:
            cur.execute("UPDATE incidents SET slack_incident_channel=%s WHERE id=%s AND org_id=%s",
                        (channel, data["incident_id"], org))
            conn.commit()
    data["slack_incident_channel"] = channel
    return channel


def member_channel(user_id: str, client, data: Dict[str, Any]) -> Optional[str]:
    """The incident's channel when Aurora can post there. Aurora never joins on its
    own: it posts once someone, or an incident.io workflow, has invited it."""
    channel = resolve(user_id, data)
    if not channel:
        return None
    info = client.get_channel_info(channel)
    if not info or not info.get("is_member") or info.get("is_archived"):
        return None
    return channel


def started_message(data: Dict[str, Any]):
    from utils.notifications.slack_notification_service import _get_incident_url
    from utils.notifications.slack_threading import escaped_fields

    title, _, _ = escaped_fields(data)
    url = _get_incident_url(data["incident_id"])
    text = (f"Aurora is investigating *{title}*. The root cause analysis will be posted "
            f"and pinned in this channel when it finishes. <{url}|Follow the investigation>")
    return text, [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


def send_rca(client, channel: str, data: Dict[str, Any], delivery_id: str) -> Dict[str, Any]:
    from utils.notifications.slack_notification_service import build_source_rca_reply

    text, blocks = build_source_rca_reply(data)
    return client.send_message(channel=channel, text=text, blocks=blocks, client_msg_id=delivery_id,
                               metadata={"event_type": RCA_EVENT, "event_payload": {"delivery_id": delivery_id}})


def find_rca(client, channel: str, delivery_id: str, since: float) -> Optional[Dict[str, Any]]:
    """The RCA this delivery already left in the channel after `since`, or None.
    Slack can accept a post whose response never arrives."""
    for message in client.get_channel_messages_since(channel, since):
        metadata = message.get("metadata") or {}
        if (metadata.get("event_type") == RCA_EVENT
                and (metadata.get("event_payload") or {}).get("delivery_id") == delivery_id):
            return message
    return None


def pin(client, channel: str, ts: str) -> bool:
    """Pin the RCA so it stays findable in a long incident conversation. Needs the
    pins:write scope; an install without it still gets the message."""
    try:
        client.pin_message(channel, ts)
        return True
    except SlackAPIError as error:
        level = logging.INFO if error.error in _PIN_GIVE_UP else logging.WARNING
        logger.log(level, "%s RCA not pinned in %s: %s", _LOG, channel, error.error)
    except Exception:
        logger.warning("%s RCA not pinned in %s", _LOG, channel, exc_info=True)
    return False
