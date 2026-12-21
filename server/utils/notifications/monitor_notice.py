"""What a monitor's incident tells people by code, with no model deciding.

found(), when a monitor's run opens an incident:
  - the incidents channel: the monitor, who set it up and what it found, when the
    org turned that on (slack_monitor_found_notifications, off by default);
  - the person who set it up, by Slack direct message, when the monitor's option
    is "found_and_cause".
concluded(), each time the incident's RCA concludes: the person who set it up is
sent the cause by direct message when the option is either value, and "the RCA was
updated" when a continuation concluded it again. The team's channel hears the cause
from the routing run.

A direct message goes through services.detection.access.message_slack_user, the one
place Aurora messages a person on Slack. Every send is in its own try, so one failed
message never stops another.
"""
import logging
import os
from typing import Any, Dict, Optional, Tuple

from services.actions.monitor_verdict import NOTIFY_FOUND_AND_CAUSE
from utils.auth.stateless_auth import get_org_preference, set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize
from utils.notifications.slack_threading import escape_mrkdwn
from utils.notifications.text_service import short_cause, short_plain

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


def _link(incident_id: str, label: str) -> str:
    """" <url|label>", or nothing when FRONTEND_URL is not set."""
    base = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
    return " <%s/incidents/%s|%s>" % (base, incident_id, label) if base else ""


def _what(name: str, summary: Optional[str]) -> str:
    """'*name* found a problem: summary' with both escaped, so neither can mention or link anyone."""
    head = "*%s* found a problem" % escape_mrkdwn(name)
    said = escape_mrkdwn(short_plain(summary, _SUMMARY_CHARS))
    return "%s: %s" % (head, said) if said else head + "."


def found_channel_text(monitor: Dict[str, Any], summary: Optional[str], incident_id: str) -> str:
    return "Monitor %s\nSet up by %s. Aurora is investigating.%s" % (
        _what(monitor["name"], summary), escape_mrkdwn(monitor.get("maker_name") or "someone"),
        _link(incident_id, "Follow the investigation"))


def found_dm_text(monitor: Dict[str, Any], summary: Optional[str], incident_id: str) -> str:
    return ("Your monitor %s\nAurora is investigating. The root cause analysis will be posted here "
            "when it finishes.%s") % (_what(monitor["name"], summary), _link(incident_id, "Follow the investigation"))


def cause_dm_text(monitor: Dict[str, Any], incident: Dict[str, Any]) -> str:
    """The root-cause paragraph, short, with the link to the full analysis; an update after a continuation."""
    name = escape_mrkdwn(monitor["name"])
    head = ("Your monitor *%s*: the RCA was updated:" % name if incident.get("continuations")
            else "Your monitor *%s*: the root cause is known." % name)
    cause = escape_mrkdwn(short_cause(incident.get("aurora_summary"), _SUMMARY_CHARS))
    return "%s%s%s" % (head, "\n" + cause if cause else "",
                       _link(incident["incident_id"], "Read the root cause analysis"))


def _dm(user_id: str, monitor: Dict[str, Any], text: str) -> bool:
    """Send the maker a direct message. False when they have no Slack account here or it failed."""
    from connectors.slack_connector.client import get_slack_client_for_user
    from services.detection.access import message_slack_user
    from utils.notifications.text_routing import _slack_id

    client = get_slack_client_for_user(user_id)
    slack_id = _slack_id(client, {
        "email": monitor.get("maker_email"),
        "slack_team_id": monitor.get("maker_slack_team_id"),
        "slack_user_id": monitor.get("maker_slack_user_id"),
    }) if client else None
    if not slack_id:
        logger.info("%s The maker of monitor %s has no Slack account in this workspace",
                    _LOG, sanitize(monitor["action_id"]))
        return False
    return message_slack_user(user_id, slack_id, text) is not None


def _post_found(user_id: str, incident_id: str, monitor: Dict[str, Any], summary: Optional[str]) -> None:
    from connectors.slack_connector.client import get_slack_client_for_user
    from utils.notifications.slack_notification_service import _get_incidents_channel_id

    client = get_slack_client_for_user(user_id)
    channel = _get_incidents_channel_id(user_id, client) if client else None
    if channel:
        client.send_message(channel=channel, text=found_channel_text(monitor, summary, incident_id))


def found(user_id: str, incident_id: str, summary: Optional[str]) -> None:
    """A monitor's run has just opened this incident. Never raises."""
    try:
        org_id, monitor = _lookup(user_id, incident_id)
    except Exception:
        logger.exception("%s Could not prepare the notice for incident %s", _LOG, sanitize(incident_id))
        return
    if not org_id or not monitor:
        return
    try:
        # Strict: an org that did not turn the post on must not get it because the read failed.
        post_found = bool(get_org_preference(org_id, FOUND_PREFERENCE, default=False, strict=True))
    except Exception:
        logger.exception("%s Could not read whether to post incident %s", _LOG, sanitize(incident_id))
        post_found = False

    if post_found:
        try:
            _post_found(user_id, incident_id, monitor, summary)
        except Exception:
            logger.exception("%s Could not post that incident %s was found", _LOG, sanitize(incident_id))
    if monitor.get("notify_maker") == NOTIFY_FOUND_AND_CAUSE:
        try:
            _dm(user_id, monitor, found_dm_text(monitor, summary, incident_id))
        except Exception:
            logger.exception("%s Could not message the maker about incident %s", _LOG, sanitize(incident_id))


def concluded(user_id: str, incident_data: Dict[str, Any]) -> bool:
    """The incident's RCA concluded: the maker is sent the cause, when the monitor asks for it.

    Returns whether the cause reached the maker: the routing run mentions them otherwise.
    Never raises.
    """
    monitor = incident_data.get("monitor")
    if not monitor or not monitor.get("notify_maker"):
        return False
    try:
        return _dm(user_id, monitor, cause_dm_text(monitor, incident_data))
    except Exception:
        logger.exception("%s Could not send the maker the cause of incident %s",
                         _LOG, sanitize(incident_data.get("incident_id")))
        return False
