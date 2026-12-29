"""
Slack notification service for sending incident alerts and updates.
Sends messages to the incidents channel in the user's connected Slack workspace.
"""

import json
import logging
import os
from typing import Dict, Any, Optional
from datetime import datetime
from connectors.slack_connector.client import SlackClient, get_slack_client_for_user, SlackAPIError
from utils.notifications.slack_threading import escape_mrkdwn, escaped_fields

logger = logging.getLogger(__name__)

FRONTEND_URL = os.getenv("FRONTEND_URL")


def _get_incidents_channel_id(user_id: str, client: SlackClient) -> Optional[str]:
    """
    Get the incidents channel ID. Checks stored credentials first,
    falls back to org preference (which survives disconnect/reconnect).
    """
    try:
        from utils.auth.stateless_auth import get_credentials_from_db, get_org_id_for_user, get_org_preference
        
        slack_creds = get_credentials_from_db(user_id, "slack")
        if slack_creds and slack_creds.get("incidents_channel_id"):
            return slack_creds["incidents_channel_id"]
        
        # Fallback: read from org preference
        org_id = get_org_id_for_user(user_id)
        if org_id:
            channel_id = get_org_preference(org_id, 'slack_incidents_channel_id')
            if channel_id:
                return channel_id
        
        logger.error(f"[SlackNotification] No Slack channel ID found for user {user_id}")
        return None
        
    except Exception:
        logger.exception("[SlackNotification] Error getting incidents channel ID")
        return None


def _format_timestamp(timestamp) -> str:
    """Format timestamp for display."""
    if isinstance(timestamp, datetime):
        return timestamp.strftime('%Y-%m-%d %H:%M:%S UTC')
    return str(timestamp) if timestamp else 'just now'


def _get_incident_url(incident_id: str) -> str:
    """Get the full URL for an incident."""
    return f"{FRONTEND_URL}/incidents/{incident_id}"


def build_source_rca_reply(data: Dict[str, Any]):
    """Render the report as a Slack message and its accessible text fallback.

    A report that replaces one already posted (`rca_change`, from
    utils.notifications.rca_change) is rendered short: people have the first
    report above it and Aurora's answer to the question that changed it, so the
    update says what changed and what the finding is now, and links to the rest."""
    from routes.slack.slack_events_helpers import format_response_for_slack

    title, _, _ = escaped_fields(data)
    url = _get_incident_url(data["incident_id"])
    change = data.get("rca_change")
    if change:
        finding = f"*Root cause:* {escape_mrkdwn(change.get('root_cause') or 'Undetermined')}"
        if change.get("fix"):
            finding += f"\n*Fix:* {escape_mrkdwn(change['fix'])}"
        return f"Updated RCA: {title}", [
            {"type": "section", "text": {"type": "mrkdwn", "text":
                f"*Updated RCA* · {title}\n*What changed:* {escape_mrkdwn(change['line'])}"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": finding}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": f"<{url}|Read the full updated report>"}]},
        ]
    report = format_response_for_slack(data["aurora_summary"], max_length=35000)
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": f"*Root cause analysis* · {title}"}}]
    # A Block Kit section allows 3,000 characters. Keep paragraph breaks and
    # include the complete report link for investigations above Slack's limit.
    while report:
        end = len(report)
        if end > 3000:
            end = report.rfind("\n", 0, 3000)
            if end < 1:
                end = report.rfind(" ", 0, 3000)
            if end < 1:
                end = 3000
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": report[:end]}})
        report = report[end:].lstrip()
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"<{url}|View full investigation>"}]})
    return f"Root cause analysis: {title}", blocks


_RCA_REPLY_EVENT = "aurora_rca_reply"


def send_source_rca_reply(client, channel: str, parent_ts: str, data: Dict[str, Any], delivery_id: str):
    """Post the findings under the provider's message without editing that message."""
    text, blocks = build_source_rca_reply(data)
    # The delivery worker verifies placement and persists any stray message for cleanup.
    # The delivery id rides along as message metadata, which find_source_rca_reply reads back.
    return client.send_message(channel=channel, thread_ts=parent_ts, text=text, blocks=blocks,
                               client_msg_id=delivery_id,
                               metadata={"event_type": _RCA_REPLY_EVENT, "event_payload": {"delivery_id": delivery_id}})


def find_source_rca_reply(client, channel: str, parent_ts: str, delivery_id: str, since: float):
    """The reply this delivery already left in the thread after `since`, or None.

    Slack can accept a post whose response never arrives. Only a message carrying
    this delivery id counts: anything else Aurora said in the thread is another post.
    """
    try:
        messages = client.get_thread_replies_since(channel, parent_ts, since)
    except SlackAPIError as error:
        if error.error != "thread_not_found":
            raise
        return None  # The parent is gone: the post that follows is removed as a stray.
    for message in messages:
        metadata = message.get("metadata") or {}
        if (metadata.get("event_type") == _RCA_REPLY_EVENT
                and (metadata.get("event_payload") or {}).get("delivery_id") == delivery_id):
            return message
    return None


CONTINUE_ACTION_PREFIX = "continue_investigation_"

_UNFINISHED_SLACK_TEXT = {
    "time_limit": "Aurora reached its time limit before finishing this investigation.",
    "stalled": "Aurora paused this investigation before finishing.",
}


def build_continue_blocks(incident_data: Dict[str, Any]) -> list:
    """A note and a Continue button for an RCA that stopped early; [] otherwise."""
    from chat.background.continuation import continuations_left

    reason = incident_data.get("unfinished_reason")
    if not reason:
        return []
    text = _UNFINISHED_SLACK_TEXT.get(
        reason, "Aurora was interrupted before finishing this investigation.",
    )
    if continuations_left(incident_data.get("continuations")) <= 0:
        return [{"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}]
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": text + " It can pick up where it left off."},
            "accessory": {
                "type": "button",
                "text": {"type": "plain_text", "text": "Continue investigating"},
                "action_id": CONTINUE_ACTION_PREFIX + str(incident_data.get("incident_id")),
                "value": str(incident_data.get("incident_id")),
            },
        },
        {"type": "divider"},
    ]


_CONTINUE_NOTICE_KEY = "aurora:continue_notice:{}"
# Longer than three back-to-back continuations at the longest time limit.
_CONTINUE_NOTICE_TTL_SECONDS = 12 * 60 * 60


def continuing_blocks(blocks: list, requested_by: str) -> list:
    """The card's blocks with its Continue button replaced by a "continuing" note.

    Shown from the click until the new report replaces the card, so the card
    no longer looks as if nothing happened.
    """
    note = {
        "type": "context",
        "elements": [{
            "type": "mrkdwn",
            "text": f":hourglass_flowing_sand: Continuing the investigation, requested by {requested_by}. "
                    "This card updates when it finishes.",
        }],
    }
    out = []
    for block in blocks or []:
        action_id = ((block or {}).get("accessory") or {}).get("action_id", "")
        out.append(note if action_id.startswith(CONTINUE_ACTION_PREFIX) else block)
    return out


# Deletes the key only while it still holds the value the caller read.
_COMPARE_AND_DELETE = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"


def _delete_if_unchanged(client, key: str, raw) -> bool:
    """Delete *key* only if it still holds *raw*, so a newer continuation's record survives."""
    if hasattr(client, "eval"):
        return bool(client.eval(_COMPARE_AND_DELETE, 1, key, raw))
    if client.get(key) == raw:  # clients without scripting
        client.delete(key)
        return True
    return False


def reserve_continue_notice(incident_id: str, token: str) -> bool:
    """Claim the incident's notice record for one Slack click, before it touches the card.

    False while another click holds it (its continuation is active or being
    started): this click must then leave the card and the notice alone. True
    without Redis, where there is no record to protect.
    """
    from utils.cache.redis_client import get_redis_client

    client = get_redis_client()
    if not client:
        return True
    try:
        return bool(client.set(
            _CONTINUE_NOTICE_KEY.format(incident_id), json.dumps({"token": token}),
            nx=True, ex=_CONTINUE_NOTICE_TTL_SECONDS,
        ))
    except Exception:
        logger.warning("[SlackNotification] Could not reserve the continuation notice for %s", incident_id)
        return True


def remember_continue_notice(
    incident_id: str, channel: str, ts: str, requested_by: str,
    card_ts: Optional[str] = None, card_blocks: Optional[list] = None, token: Optional[str] = None,
) -> None:
    """Keep where the "Continuing the investigation" thread notice is, to update it at the end.

    Written by the click that reserved the record (*token*), or one whose
    continuation was accepted. The card's original blocks are kept too, to put
    its button back if the continuation never runs.
    """
    from utils.cache.redis_client import get_redis_client

    client = get_redis_client()
    if not client:
        return
    try:
        client.set(
            _CONTINUE_NOTICE_KEY.format(incident_id),
            json.dumps({"channel": channel, "ts": ts, "requested_by": requested_by,
                        "card_ts": card_ts, "card_blocks": card_blocks, "token": token}),
            ex=_CONTINUE_NOTICE_TTL_SECONDS,
        )
    except Exception:
        logger.warning("[SlackNotification] Could not remember the continuation notice for %s", incident_id)


def forget_continue_notice(incident_id: str, token: str) -> None:
    """Drop the record a click reserved (*token*) whose continuation never started.

    Another click's record is left alone.
    """
    from utils.cache.redis_client import get_redis_client

    client = get_redis_client()
    if client:
        try:
            key = _CONTINUE_NOTICE_KEY.format(incident_id)
            raw = client.get(key)
            if raw and json.loads(raw).get("token") == token:
                _delete_if_unchanged(client, key, raw)
        except Exception:
            logger.debug("[SlackNotification] Could not drop the continuation notice for %s", incident_id)


_NOTICE_TEXT = {
    "finished": "The continued investigation (requested by {who}) finished. The report above is updated.",
    "stopped": ("The continued investigation (requested by {who}) stopped again before finishing. "
                "The report above is updated with what it found."),
    "failed": ("The continued investigation (requested by {who}) could not write a new report. "
               "The earlier report above is kept."),
    "blocked": ("The continuation requested by {who} could not start, so nothing was spent. "
                "The earlier report above is kept and can be continued again."),
}


def finish_continue_notice(
    user_id: str, incident_data: Dict[str, Any], failed: bool = False, blocked: bool = False,
) -> bool:
    """Say in the thread notice how the continuation ended. False when there is none to update.

    The notice's record is kept until Slack accepts the update, so a later
    notification can retry it. A blocked continuation also gets its card's
    button back.
    """
    from utils.cache.redis_client import get_redis_client

    incident_id = str(incident_data.get("incident_id") or "")
    redis_client = get_redis_client()
    if not incident_id or not redis_client:
        return False
    key = _CONTINUE_NOTICE_KEY.format(incident_id)
    try:
        raw = redis_client.get(key)
        if not raw:
            return False
        notice = json.loads(raw)
        if not notice.get("ts"):
            return False  # a click's reservation: no notice was posted yet
    except Exception:
        logger.warning("[SlackNotification] Could not read the continuation notice for %s", incident_id)
        return False
    if blocked:
        outcome = "blocked"
    elif failed:
        outcome = "failed"
    else:
        outcome = "stopped" if incident_data.get("unfinished_reason") else "finished"
    text = _NOTICE_TEXT[outcome].format(who=notice.get("requested_by") or "someone")
    try:
        client = get_slack_client_for_user(user_id)
        if not client:
            return False
        client.update_message(notice["channel"], notice["ts"], text, blocks=[])
        if blocked and notice.get("card_ts") and notice.get("card_blocks"):
            client.update_message(notice["channel"], notice["card_ts"], "Investigation",
                                  blocks=notice["card_blocks"])
    except Exception:
        logger.warning("[SlackNotification] Could not update the continuation notice for %s", incident_id)
        return False
    try:
        # Only the record this call completed: a continuation started meanwhile keeps its own.
        _delete_if_unchanged(redis_client, key, raw)
    except Exception:
        logger.debug("[SlackNotification] Could not clear the continuation notice for %s", incident_id)
    return True


def send_slack_action_started_notification(user_id: str, action_data: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """
    Send Slack notification when an action starts running.

    Args:
        user_id: User ID
        action_data: Dictionary with action_name, run_id, session_id, started_at

    Returns:
        Dict with 'ts' and 'channel_id' if sent successfully, None otherwise
    """
    try:
        client = get_slack_client_for_user(user_id)
        if not client:
            return None

        channel_id = _get_incidents_channel_id(user_id, client)
        if not channel_id:
            return None

        action_name = action_data.get('action_name', 'Unknown Action')

        detail_text = f"*Action:* {action_name}\n*Status:* Running"

        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "Action Started"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": detail_text
                }
            }
        ]

        from routes.slack.slack_events_helpers import validate_slack_blocks
        if not validate_slack_blocks(blocks):
            simple_text = f"*Action Started:* {action_name}"
            result = client.send_message(channel=channel_id, text=simple_text)
            if result and result.get('ts'):
                return {'ts': result['ts'], 'channel_id': channel_id}
            return None

        result = client.send_message(
            channel=channel_id,
            text=f"Action Started: {action_name}",
            blocks=blocks
        )

        if result and result.get('ts'):
            logger.info(f"[SlackNotification] Sent action started notification for '{action_name}'")
            return {'ts': result['ts'], 'channel_id': channel_id}
        return None

    except Exception:
        logger.exception("[SlackNotification] Error sending action started notification")
        return None


def _delete_start_message(client: SlackClient, action_data: Dict[str, Any], fallback_channel: str) -> None:
    """Delete the 'Action Started' message if its ts was stored."""
    start_msg_ts = action_data.get('start_message_ts')
    if not start_msg_ts:
        return
    channel = action_data.get('start_message_channel') or fallback_channel
    try:
        client.delete_message(channel=channel, ts=start_msg_ts)
        logger.info(f"[SlackNotification] Deleted action started message {start_msg_ts}")
    except Exception as e:
        logger.warning(f"[SlackNotification] Failed to delete started message: {e}")


def send_slack_action_completed_notification(user_id: str, action_data: Dict[str, Any]) -> bool:
    """
    Send Slack notification when an action completes (success or error).
    Deletes the "Action Started" message if one was stored.

    Args:
        user_id: User ID
        action_data: Dictionary with action_name, run_id, status, error, session_id, completed_at

    Returns:
        True if message sent successfully, False otherwise
    """
    try:
        client = get_slack_client_for_user(user_id)
        if not client:
            return False

        channel_id = _get_incidents_channel_id(user_id, client)
        if not channel_id:
            return False

        action_name = action_data.get('action_name', 'Unknown Action')
        status = action_data.get('status', 'unknown')
        error_message = action_data.get('error')
        result_summary = action_data.get('result_summary')
        session_id = action_data.get('session_id', '')
        session_url = f"{FRONTEND_URL}/chat?sessionId={session_id}" if session_id else None

        status_emoji = ":white_check_mark:" if status == 'success' else ":x:"
        status_text = "Completed Successfully" if status == 'success' else "Failed"

        detail_text = f"*Action:* {action_name}\n*Status:* {status_emoji} {status_text}"
        if result_summary:
            detail_text += f"\n*Result:* {result_summary}"
        if error_message:
            truncated_error = error_message[:200] + "..." if len(error_message) > 200 else error_message
            detail_text += f"\n*Error:* {truncated_error}"

        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "Action Complete"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": detail_text
                }
            }
        ]

        if session_url:
            blocks[1]["accessory"] = {
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": "View Session"
                },
                "url": session_url,
            }

        from routes.slack.slack_events_helpers import validate_slack_blocks
        if not validate_slack_blocks(blocks):
            simple_text = f"*Action Complete:* {action_name} — {status_text}"
            result = client.send_message(channel=channel_id, text=simple_text)
            if result is not None:
                _delete_start_message(client, action_data, channel_id)
                return True
            return False

        result = client.send_message(
            channel=channel_id,
            text=f"Action Complete: {action_name} — {status_text}",
            blocks=blocks
        )

        if result:
            _delete_start_message(client, action_data, channel_id)
            logger.info(f"[SlackNotification] Sent action completed notification for '{action_name}' ({status})")
            return True
        return False

    except Exception:
        logger.exception("[SlackNotification] Error sending action completed notification")
        return False
