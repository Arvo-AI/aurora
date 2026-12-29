"""The Slack channel incident.io opens for one incident.

People work the incident there, so that is where the finished RCA goes, pinned:
as a reply under the post incident.io opens the channel with, or as its own
message when the workspace turned thread replies off. Aurora can also say there
that it is investigating, for workspaces that turned that on.
"""
import json
import logging
import re
import time
from typing import Any, Dict, Optional

from connectors.slack_connector.client import SlackAPIError, SlackRateLimited
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)
_LOG = "[IncidentChannel]"
RCA_EVENT = "aurora_rca_reply"
STARTED_EVENT = "aurora_rca_started"
# Org preferences, set on the Slack manage page.
REPLY_IN_THREAD = "slack_rca_reply_in_thread"            # default on
PIN = "slack_rca_pin_in_incident_channel"                # default on
ANNOUNCE = "slack_incident_channel_announcements"        # default off
_INCIDENTIO_APP = "A01DEGPUHHC"
# A Slack channel id. Until it has opened the channel, incident.io sends the text
# "not_created_yet" in its place, which must never be taken for a channel.
CHANNEL_ID_PATTERN = "^[CG][A-Z0-9]+$"
_CHANNEL_ID = re.compile(CHANNEL_ID_PATTERN)


def channel_id(value: Any) -> Optional[str]:
    """`value` when it is a Slack channel id, else None."""
    return value if isinstance(value, str) and _CHANNEL_ID.fullmatch(value) else None
# incident.io posts the incident in its channel as it creates the channel.
_OPENING_POSTS_SECONDS = 900
_PROGRESS_KEY = "rca:incident-opening:v1:"
_PROGRESS_SECONDS = 3600
# Slack refuses these for good: a pin is a convenience, never worth a retry.
_PIN_GIVE_UP = {"missing_scope", "already_pinned", "not_pinnable", "permission_denied", "too_many_pins"}
_UNPIN_GIVE_UP = {"missing_scope", "no_pin", "not_pinned", "message_not_found", "permission_denied"}


class LookupContinues(Exception):
    """Slack limited the opening-post lookup after it had read a page further: the
    attempt made progress, so the next one is a continuation, not a retry of a failure."""

    def __init__(self, retry_after: Optional[int]):
        super().__init__(retry_after)
        self.retry_after = retry_after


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
    return channel_id(incident.get("slack_channel_id"))


def resolve(user_id: str, data: Dict[str, Any]) -> Optional[str]:
    """The incident's own Slack channel id, or None. Remembered on the incident row
    once known, so a later invitation to that channel can be tied back to it."""
    if data.get("source_type") != "incidentio":
        return None
    if channel_id(data.get("slack_incident_channel")):
        return data["slack_incident_channel"]
    meta = data.get("alert_metadata") or {}
    channel = channel_id(meta.get("slackChannelId"))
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


def membership(user_id: str, client, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Slack's record of the incident's channel when Aurora can post there, else None.
    Aurora never joins on its own: it posts once someone, or an incident.io workflow,
    has invited it. A lookup that fails raises, so that a rate limit or a timeout is
    retried and never read as "not invited"."""
    channel = resolve(user_id, data)
    if not channel:
        return None
    try:
        info = client._make_request("GET", "conversations.info", {"channel": channel},
                                    timeout=15, max_retries=1).get("channel") or {}
    except SlackAPIError as error:
        if error.error == "channel_not_found":  # another workspace, or private and not invited
            return None
        raise
    if not info.get("is_member") or info.get("is_archived"):
        return None
    return dict(info, id=channel)


def _is_incidentio_post(message: Dict[str, Any]) -> bool:
    """A top-level message by the incident.io Slack app."""
    ts = message.get("ts")
    app = message.get("app_id") or (message.get("bot_profile") or {}).get("app_id")
    return bool(ts) and app == _INCIDENTIO_APP and message.get("thread_ts") in (None, ts)


def _read_progress(cache, key: str) -> Dict[str, Any]:
    try:
        saved = cache.get(key) if cache is not None else None
        return json.loads(saved) if saved else {}
    except Exception:
        logger.warning("%s Opening-post progress unavailable", _LOG)
        return {}


def _write_progress(cache, key: str, progress: Optional[Dict[str, Any]]) -> bool:
    """True when the progress is kept for the next attempt."""
    if cache is None:
        return False
    try:
        if progress is None:
            cache.delete(key)
        else:
            cache.setex(key, _PROGRESS_SECONDS, json.dumps(progress))
        return True
    except Exception:
        logger.warning("%s Could not keep opening-post progress", _LOG)
        return False


def _opening_page(client, params: Dict[str, Any], cursor: Optional[str], cache, key: str):
    """One page: the incident.io posts on it, and the cursor of the next page or None."""
    if cursor:
        params["cursor"] = cursor
    try:
        page = client._make_request("GET", "conversations.history", params, timeout=10, max_retries=0)
    except SlackAPIError as error:
        if error.error == "invalid_cursor":  # kept too long: the next attempt starts over
            _write_progress(cache, key, None)
        raise
    following = (page.get("response_metadata") or {}).get("next_cursor")
    if not following and page.get("has_more"):
        raise ValueError("Incomplete Slack history page")
    return [message["ts"] for message in page.get("messages") or [] if _is_incidentio_post(message)], following


def _next_opening_page(client, params: Dict[str, Any], cursor: Optional[str], cache, key: str, advanced: bool):
    """_opening_page, where a rate limit after this attempt kept a later cursor is a
    continuation (LookupContinues) rather than a failure."""
    try:
        return _opening_page(client, params, cursor, cache, key)
    except SlackRateLimited as error:
        if advanced:
            raise LookupContinues(error.retry_after) from error
        raise


def incidentio_post(client, info: Dict[str, Any], cache=None) -> Optional[str]:
    """The ts of the post incident.io opened the channel with: its first top-level
    message in the channel's first minutes. The channel holds one incident, so no link
    has to be matched and no time since the webhook has to be respected. Raises unless
    Slack gave every page.

    A workspace may allow one history call a minute, and a busy channel has more than
    one page. With a `cache`, the pages already read are kept: the attempt after a
    rate limit carries on from the next page, and the answer is read once. A rate
    limit after this attempt kept a later cursor raises LookupContinues.

    No post is a final answer only once the opening minutes are over: until then
    incident.io may still post, so the next attempt reads the channel again."""
    key = _PROGRESS_KEY + info["id"]
    progress = _read_progress(cache, key)
    if progress.get("done"):
        return progress.get("post")
    post, cursor = progress.get("post"), progress.get("cursor")
    created = float(info.get("created") or 0)
    window_end = created + _OPENING_POSTS_SECONDS
    params = {"channel": info["id"], "oldest": f"{created:.6f}",
              "latest": f"{window_end:.6f}", "limit": 100}
    advanced = False  # a later cursor is kept: the next attempt starts past this one's pages
    while True:
        found, cursor = _next_opening_page(client, params, cursor, cache, key, advanced)
        post = min(found + ([post] if post else []), key=float, default=None)
        if not cursor:
            final = post is not None or time.time() >= window_end
            _write_progress(cache, key, {"done": True, "post": post} if final else None)
            return post
        advanced = _write_progress(cache, key, {"post": post, "cursor": cursor})


def started_message(data: Dict[str, Any]):
    from utils.notifications.slack_notification_service import _get_incident_url
    from utils.notifications.slack_threading import escaped_fields

    title, _, _ = escaped_fields(data)
    url = _get_incident_url(data["incident_id"])
    text = (f"Aurora is investigating *{title}*. The root cause analysis will be posted "
            f"here when it finishes. <{url}|Follow the investigation>")
    return text, [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


def send_started(client, channel: str, data: Dict[str, Any], delivery_id: str) -> Dict[str, Any]:
    text, blocks = started_message(data)
    return client.send_message(channel=channel, text=text, blocks=blocks, client_msg_id=delivery_id,
                               metadata={"event_type": STARTED_EVENT, "event_payload": {"delivery_id": delivery_id}})


def send_rca(client, channel: str, data: Dict[str, Any], delivery_id: str) -> Dict[str, Any]:
    from utils.notifications.slack_notification_service import build_source_rca_reply

    text, blocks = build_source_rca_reply(data)
    return client.send_message(channel=channel, text=text, blocks=blocks, client_msg_id=delivery_id,
                               metadata={"event_type": RCA_EVENT, "event_payload": {"delivery_id": delivery_id}})


def find_posted(client, channel: str, event: str, delivery_id: str, since: float) -> Optional[Dict[str, Any]]:
    """The channel message this delivery already left after `since`, or None.
    Slack can accept a post whose response never arrives."""
    for message in client.get_channel_messages_since(channel, since):
        metadata = message.get("metadata") or {}
        if (metadata.get("event_type") == event
                and (metadata.get("event_payload") or {}).get("delivery_id") == delivery_id):
            return message
    return None


def pin(client, channel: str, ts: str) -> bool:
    """Pin the RCA, a thread reply or its own message, so it stays findable in a long
    incident conversation. Needs the pins:write scope; an install without it still
    gets the RCA. True when the message is pinned, by this call or already."""
    try:
        client.pin_message(channel, ts)
        return True
    except SlackAPIError as error:
        if error.error == "already_pinned":
            return True
        level = logging.INFO if error.error in _PIN_GIVE_UP else logging.WARNING
        logger.log(level, "%s RCA not pinned in %s: %s", _LOG, channel, error.error)
    except Exception:
        logger.warning("%s RCA not pinned in %s", _LOG, channel, exc_info=True)
    return False


def unpin(client, channel: str, ts: str) -> bool:
    """Take the pin off an RCA that a newer one has replaced, so the channel's pins
    show one RCA, the current one, and an incident with many updates never fills
    Slack's limit of pins. False when Slack could not be asked this time, so the
    pin may still be there. True when it is off, or never will be by asking again
    (someone unpinned it already, the message is gone, the scope is missing)."""
    try:
        client.unpin_message(channel, ts)
        return True
    except SlackAPIError as error:
        if error.error in _UNPIN_GIVE_UP:
            logger.info("%s Earlier RCA not unpinned in %s: %s", _LOG, channel, error.error)
            return True
        logger.warning("%s Earlier RCA not unpinned in %s: %s", _LOG, channel, error.error)
    except Exception:
        logger.warning("%s Earlier RCA not unpinned in %s", _LOG, channel, exc_info=True)
    return False
