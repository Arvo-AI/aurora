"""What a monitor's incident tells people by code, with no model deciding.

found(), when a monitor's run opens an incident:
  - the incidents channel: the monitor, who set it up and what it found, unless the
    org turned that off (slack_monitor_found_notifications, on by default);
  - the person who set it up, by Slack direct message, when the monitor's option is on.
concluded(), when the incident's RCA concludes: that direct message again, with the
cause, under the same option. The team's channel hears the cause from the routing run.

A direct message is chat.postMessage to the person's Slack user id: Slack opens the
conversation itself, with the chat:write permission Aurora already has. Every send
is in its own try, so one failed message never stops another, and each one sent is
recorded on the incident (notified.py).
"""
import logging
import os
from typing import Any, Dict, Optional, Tuple

from utils.auth.stateless_auth import get_org_preference, set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize
from utils.notifications import notified
from utils.notifications.slack_threading import escape_mrkdwn

logger = logging.getLogger(__name__)

_LOG = "[MonitorNotice]"
FOUND_PREFERENCE = "slack_monitor_found_notifications"
_SUMMARY_CHARS = 300


def _lookup(user_id: str, incident_id: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """(org id, the monitor that opened the incident) or (org id, None)."""
    from services.actions.monitor_incidents import monitor_of

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        if not org_id:
            return None, None
        return org_id, monitor_of(cur, incident_id)


def _follow(incident_id: str) -> str:
    """" <url|Follow the investigation>", or nothing when FRONTEND_URL is not set."""
    base = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
    return " <%s/incidents/%s|Follow the investigation>" % (base, incident_id) if base else ""


def _what(name: str, summary: Optional[str]) -> str:
    """'*name* found a problem: summary.' with both escaped, so neither can mention or link anyone."""
    head = "*%s* found a problem" % escape_mrkdwn(name)
    said = (summary or "").strip()[:_SUMMARY_CHARS]
    return "%s: %s" % (head, escape_mrkdwn(said)) if said else head + "."


def found_channel_text(monitor: Dict[str, Any], summary: Optional[str], incident_id: str) -> str:
    return "Monitor %s\nSet up by %s. Aurora is investigating.%s" % (
        _what(monitor["name"], summary), escape_mrkdwn(monitor.get("maker_name") or "someone"),
        _follow(incident_id))


def found_dm_text(monitor: Dict[str, Any], summary: Optional[str], incident_id: str) -> str:
    return ("Your monitor %s\nAurora is investigating. The root cause analysis will be posted here "
            "when it finishes.%s") % (_what(monitor["name"], summary), _follow(incident_id))


def _maker_slack_id(client: Any, monitor: Dict[str, Any]) -> Optional[str]:
    from utils.notifications.text_routing import _slack_id

    return _slack_id(client, {
        "email": monitor.get("maker_email"),
        "slack_team_id": monitor.get("maker_slack_team_id"),
        "slack_user_id": monitor.get("maker_slack_user_id"),
    })


def _dm(client: Any, org_id: str, incident_id: str, monitor: Dict[str, Any], text: str, kind: str) -> bool:
    """Send the maker a direct message and record it. False when they have no Slack account here."""
    slack_id = _maker_slack_id(client, monitor)
    if not slack_id:
        logger.info("%s The maker of monitor %s has no Slack account in this workspace",
                    _LOG, sanitize(monitor["action_id"]))
        return False
    sent = client.send_message(channel=slack_id, text=text) or {}
    notified.add(org_id, incident_id, {
        "via": "dm", "kind": kind, "channel_id": sent.get("channel"), "ts": sent.get("ts"),
        "people": [monitor["maker_id"]], "by": "code",
    })
    return True


def _post_found(client: Any, user_id: str, org_id: str, incident_id: str,
                monitor: Dict[str, Any], summary: Optional[str]) -> None:
    from utils.notifications.slack_notification_service import _get_incidents_channel_id

    channel = _get_incidents_channel_id(user_id, client)
    if not channel:
        return
    sent = client.send_message(channel=channel, text=found_channel_text(monitor, summary, incident_id)) or {}
    notified.add(org_id, incident_id, {
        "via": "slack", "kind": "opened", "channel_id": channel, "ts": sent.get("ts"), "by": "code",
    })


def found(user_id: str, incident_id: str, summary: Optional[str]) -> None:
    """A monitor's run has just opened this incident. Never raises."""
    try:
        org_id, monitor = _lookup(user_id, incident_id)
        if not org_id or not monitor:
            return
        from connectors.slack_connector.client import get_slack_client_for_user

        client = get_slack_client_for_user(user_id)
        if client is None:
            return
    except Exception:
        logger.exception("%s Could not prepare the notice for incident %s", _LOG, sanitize(incident_id))
        return
    try:
        # Strict: an org that turned the post off must not get it because the read failed.
        post_found = bool(get_org_preference(org_id, FOUND_PREFERENCE, default=True, strict=True))
    except Exception:
        logger.exception("%s Could not read whether to post incident %s", _LOG, sanitize(incident_id))
        post_found = False

    if post_found:
        try:
            _post_found(client, user_id, org_id, incident_id, monitor, summary)
        except Exception:
            logger.exception("%s Could not post that incident %s was found", _LOG, sanitize(incident_id))
    if monitor.get("notify_maker"):
        try:
            _dm(client, org_id, incident_id, monitor, found_dm_text(monitor, summary, incident_id), "opened")
        except Exception:
            logger.exception("%s Could not message the maker about incident %s", _LOG, sanitize(incident_id))


def concluded(user_id: str, org_id: str, incident_data: Dict[str, Any]) -> bool:
    """The incident's RCA concluded: the maker is sent the cause, when the monitor asks for it.

    Returns whether the maker has the cause by direct message, now or from an earlier
    conclusion: the routing run mentions them otherwise. Never raises.
    """
    monitor = incident_data.get("monitor")
    if not monitor or not monitor.get("notify_maker"):
        return False
    incident_id = incident_data["incident_id"]
    try:
        record = notified.entries(org_id, incident_id)
        if record is None:
            return False  # unreadable: sending could repeat a message already sent
        maker = monitor.get("maker_id")
        if any(e.get("via") == "dm" and e.get("kind") == "cause" and maker in (e.get("people") or [])
               for e in record):
            return True  # already sent to this maker: a second conclusion sends nothing
        from connectors.slack_connector.client import get_slack_client_for_user
        from utils.notifications.text_service import investigation_completed_text

        client = get_slack_client_for_user(user_id)
        if client is None:
            return False
        return _dm(client, org_id, incident_id, monitor,
                   escape_mrkdwn(investigation_completed_text(incident_data)), "cause")
    except Exception:
        logger.exception("%s Could not send the maker the cause of incident %s", _LOG, sanitize(incident_id))
        return False
