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
from utils.db.connection_pool import db_pool
from utils.auth.stateless_auth import set_rls_context
from utils.log_sanitizer import sanitize, hash_for_log
from utils.notifications.slack_threading import (
    KEPT_REPLIES,
    LOOKUP_FAILED,
    build_fold_pointer,
    build_folded_stub,
    build_recurrence_footer,
    build_recurrence_reply,
    clear_anchor_message_ts,
    clear_child_started_message,
    error_block,
    escape_mrkdwn,
    escaped_fields,
    is_folded_child,
    lookup_message,
    placed_thread_ts,
    post_with_thread_fallback,
    record_thread_parent,
    try_post_threaded,
    try_update_in_place,
    update_anchor_recurrence_footer,
)

logger = logging.getLogger(__name__)

SLACK_MAX_BLOCKS = 50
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


def send_slack_investigation_started_notification(user_id: str, incident_data: Dict[str, Any]) -> bool:
    """
    Send Slack notification when RCA investigation starts.
    
    Args:
        user_id: User ID to send notification to
        incident_data: Dictionary containing incident details
            - incident_id: UUID of the incident
            - alert_title: Alert title
            - severity: Alert severity
            - service: Affected service
            - source_type: Monitoring platform
            - started_at: Investigation start timestamp
            
    Returns:
        True if message sent successfully, False otherwise
    """
    try:
        client = get_slack_client_for_user(user_id)
        if not client:
            return False
        
        channel_id = _get_incidents_channel_id(user_id, client)
        if not channel_id:
            logger.error(f"[SlackNotification] Could not find incidents channel for user {user_id}")
            return False
        
        # Extract incident data (mrkdwn-escaped: titles come from webhooks)
        incident_id = incident_data.get('incident_id', 'unknown')
        alert_title, severity, service = escaped_fields(incident_data)
        source_type = escape_mrkdwn(incident_data.get('source_type', 'monitoring platform'))
        started_at = incident_data.get('started_at')
        
        # Format data
        incident_url = _get_incident_url(incident_id)
        
        # Get owner information (same logic as completed notification)
        owner_name = "user"
        try:
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cursor:
                    set_rls_context(cursor, conn, user_id, log_prefix="[SlackNotification:started]")
                    cursor.execute(
                        "SELECT email FROM users WHERE id = (SELECT user_id FROM incidents WHERE id = %s)",
                        (incident_id,)
                    )
                    owner_row = cursor.fetchone()
                    if owner_row and owner_row[0]:
                        owner_name = owner_row[0].split('@')[0]
        except Exception as e:
            logger.warning(f"[SlackNotification] Could not fetch owner name: {e}")

        # Build Slack message with blocks for better formatting
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "Investigation Started"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"_Investigation by {owner_name}_"
                },
                "accessory": {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": "View Investigation"
                    },
                    "url": incident_url,
                    "style": "primary"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Alert:* {alert_title}\n*Severity:* {severity}\n*Service:* {service}\n*Status:* In Progress\n\nAurora is analyzing this incident from {source_type}"
                }
            }
        ]
        
        # Validate blocks
        from routes.slack.slack_events_helpers import validate_slack_blocks
        text = f"Investigation Started: {alert_title}"  # Fallback text
        if not validate_slack_blocks(blocks):
            logger.error("[SlackNotification] Block validation failed for 'started' notification")
            text, blocks = f"*Investigation Started*\n\n{alert_title}\n\nView: {incident_url}", None

        # A late or re-started investigation joins the incident's existing
        # thread (e.g. a Failed card the stall sweep already posted) instead
        # of opening a second top-level card. The post becomes the thread
        # parent only when it landed top-level and no live parent is stored.
        stored_ts = incident_data.get('slack_message_ts')
        try:
            result = post_with_thread_fallback(client, channel=channel_id, text=text, blocks=blocks, thread_ts=stored_ts)
        except SlackAPIError as e:
            # not_in_channel → join the incidents channel once and retry so the
            # anchor 'Started' message (which the whole thread hangs off) lands.
            if not _join_channel_if_needed(client, channel_id, e):
                raise
            result = post_with_thread_fallback(client, channel=channel_id, text=text, blocks=blocks, thread_ts=stored_ts)
        record_thread_parent(client, channel=channel_id, user_id=user_id, incident_id=incident_id,
                             result=result, stored=stored_ts)
        logger.info(f"[SlackNotification] Sent 'started' notification for incident {incident_id}")
        return True
            
    except Exception:
        logger.exception("[SlackNotification] Error sending started notification for incident %s",
                         incident_data.get("incident_id", "unknown"))
        return False
    
def _post_recurrence_reply(client: SlackClient, channel_id: str, user_id: str, incident_data: Dict[str, Any], *,
                           incident_url: str, error_text: Optional[str] = None) -> bool:
    """Folded child: compact reply under the anchor's Started message, then
    retire the child's own Started message. False when the incident is not a
    folded child, the anchor has no live thread parent, or the reply could
    not be threaded (the caller posts the full card instead)."""
    thread_ts = incident_data.get('anchor_slack_message_ts')
    if not is_folded_child(incident_data) or not thread_ts:
        return False
    incident_id = incident_data.get('incident_id')
    anchor_id = incident_data['recurrence_of']
    anchor_message = lookup_message(client, channel=channel_id, ts=thread_ts)
    if anchor_message is None:
        # Forget it so later siblings stop trying; this incident is then
        # placed like a standalone one (_post_incident_card).
        logger.info(f"[SlackNotification] Anchor {anchor_id} thread parent {thread_ts} is gone; forgetting it")
        clear_anchor_message_ts(user_id, anchor_id, thread_ts)
        return False
    from routes.slack.slack_events_helpers import validate_slack_blocks
    anchor_url = _get_incident_url(anchor_id)
    text, reply_blocks = build_recurrence_reply(
        incident_data, incident_url=incident_url, anchor_url=anchor_url, error_text=error_text,
    )
    result = try_post_threaded(
        client,
        channel=channel_id,
        text=text,
        blocks=reply_blocks if validate_slack_blocks(reply_blocks) else None,
        thread_ts=thread_ts,
        require_threaded=True,
    )
    if not result:
        return False
    if placed_thread_ts(result) != thread_ts:
        # A stray top-level compact card that could not be removed: it is
        # visible, so no second card — but the child's Started message stays
        # its thread key.
        logger.warning(
            f"[SlackNotification] Recurrence reply for {incident_id} landed top-level "
            f"(anchor {thread_ts} gone); keeping its Started message"
        )
        return True
    logger.info(
        f"[SlackNotification] Posted {'failed' if error_text else 'completed'} as recurrence reply for "
        f"{incident_id} under anchor {anchor_id}"
    )
    # The channel view only shows the anchor card: mark it as still firing
    # (reusing the lookup above instead of fetching the card again).
    update_anchor_recurrence_footer(
        client, channel=channel_id, anchor_ts=thread_ts, incident_data=incident_data,
        message=None if anchor_message is LOOKUP_FAILED else anchor_message,
    )
    outcome = clear_child_started_message(client, channel=channel_id, user_id=user_id, incident_data=incident_data)
    if outcome == KEPT_REPLIES:
        # People are talking in the child's own thread: turn its card into a
        # pointer to the anchor instead of leaving it "In Progress" forever,
        # and post one line in the thread so its followers are told.
        stub_text, stub_blocks = build_folded_stub(
            incident_data, incident_url=incident_url, anchor_url=anchor_url, error_text=error_text,
        )
        try:
            try_update_in_place(
                client, channel=channel_id, ts=incident_data['slack_message_ts'], text=stub_text,
                blocks=stub_blocks if validate_slack_blocks(stub_blocks) else None,
            )
            try_post_threaded(
                client, channel=channel_id, text=build_fold_pointer(incident_data, anchor_url=anchor_url),
                blocks=None, thread_ts=incident_data['slack_message_ts'], require_threaded=True,
            )
        except Exception as e:
            # Best effort: the outcome already landed in the anchor's thread.
            logger.warning(f"[SlackNotification] Could not mark kept Started card for {incident_id} as folded: {e}")
    return True


def _post_incident_card(client: SlackClient, channel_id: str, user_id: str, incident_data: Dict[str, Any], *,
                        kind: str, blocks: list, error_text: Optional[str] = None) -> bool:
    """Full Complete/Failed card for the incident. The incident's own Started
    message is updated in place into the final card when Slack still has it
    (thread and ts preserved), otherwise the card is posted under it, or
    top-level when there is no Started message at all. A Failed card never
    replaces the card of an investigation that already produced a result
    (analyzed_at set — a follow-up chat or the stall sweep failing after the
    RCA completed): it is threaded under it instead. A group root's card
    keeps its recurrence footer. A top-level post becomes the incident's own
    thread parent — never another incident's, since slack_message_ts also
    routes @mentions to the incident it belongs to."""
    incident_id = incident_data.get('incident_id', 'unknown')
    alert_title = escaped_fields(incident_data)[0]
    incident_url = _get_incident_url(incident_id)
    if not is_folded_child(incident_data) and (incident_data.get('group_size') or 1) > 1:
        # Rebuilding the anchor's card must not drop what its recurrences added.
        blocks = [*blocks, build_recurrence_footer(incident_data)]
    if kind == "failed":
        text = f"Investigation Failed: {alert_title}"
        simple_text = (
            f"*Investigation Failed*\n\n{alert_title}\n\nError: {escape_mrkdwn(error_text)}"
            f"\n\nView incident: {incident_url}"
        )
    else:
        text = f"Analysis Complete: {alert_title}"
        simple_text = f"*Analysis Complete*\n\n{alert_title}\n\nView full report: {incident_url}"
    from routes.slack.slack_events_helpers import validate_slack_blocks
    if not validate_slack_blocks(blocks):
        logger.error(f"[SlackNotification] Block validation failed for incident {incident_id}")
        text, blocks = simple_text, None
    stored_ts = incident_data.get('slack_message_ts')
    replace_in_place = kind == "completed" or not incident_data.get('analyzed_at')
    if stored_ts and replace_in_place and try_update_in_place(client, channel=channel_id, ts=stored_ts, text=text, blocks=blocks):
        logger.info(f"[SlackNotification] Replaced Started message {stored_ts} with the '{kind}' card for incident {incident_id}")
        return True
    result = post_with_thread_fallback(client, channel=channel_id, text=text, blocks=blocks, thread_ts=stored_ts)
    placed_in = placed_thread_ts(result)
    record_thread_parent(client, channel=channel_id, user_id=user_id, incident_id=incident_id,
                         result=result, stored=stored_ts)
    logger.info(
        f"[SlackNotification] Sent '{kind}' notification for incident {incident_id}"
        + (f" in thread {placed_in}" if placed_in else " top-level")
    )
    return True


def _join_channel_if_needed(client: SlackClient, channel_id: str, err: SlackAPIError) -> bool:
    """If a post failed with ``not_in_channel``, try to join the channel once.

    Aurora acting like a teammate: join the public channel it's meant to post in,
    then let the caller retry. Returns True if a join was attempted (caller should
    retry), False otherwise. Private channels can't be self-joined (need an
    invite) — Slack returns ``channel_not_found``/``not_in_channel`` and the join
    call fails, so we surface a clear log instead of silently looping.
    """
    if "not_in_channel" not in str(err):
        return False
    logger.info("[SlackNotification] Not in channel %s; attempting to join before retry",
                hash_for_log(channel_id))
    joined = client.join_channel(channel_id)
    if not joined:
        logger.warning("[SlackNotification] Could not join channel %s (private, or bot lacks "
                       "channels:join) — message not delivered here", hash_for_log(channel_id))
    return bool(joined)


def build_source_rca_reply(data: Dict[str, Any]):
    """Render the report as a Slack message and its accessible text fallback."""
    from routes.slack.slack_events_helpers import format_response_for_slack

    title, _, _ = escaped_fields(data)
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
    url = _get_incident_url(data["incident_id"])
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


def send_slack_investigation_completed_notification(
    user_id: str,
    incident_data: Dict[str, Any],
    post_primary_card: bool = True,
) -> bool:
    """
    Send Slack notification when RCA investigation completes.

    post_primary_card: whether to post the structured card to the incidents
        channel. This mirrors the org's "Investigation Complete" toggle. When
        False, the incidents-channel card (and its folded-recurrence reply) is
        skipped, but the description-driven routing to team channels still runs
        — routing is the core teammate behaviour and is gated per-channel by the
        Slack memory, not by this toggle.

    Args:
        user_id: User ID to send notification to
        incident_data: Dictionary containing incident details
            - incident_id: UUID of the incident
            - alert_title: Alert title
            - severity: Alert severity
            - service: Affected service
            - source_type: Monitoring platform
            - started_at: Investigation start timestamp
            - analyzed_at: Investigation completion timestamp
            - aurora_summary: RCA summary text
            - status: Incident status
            - slack_message_ts: This incident's "Investigation Started" ts (thread parent)
            - recurrence_of: Anchor incident id when folded (dedup layer 1), else None
            - anchor_slack_message_ts: Anchor's "Investigation Started" ts
            - anchor_alert_title: Anchor's alert title
            - occurrence_number / group_size: Position in the recurrence group

    Placement (dedup layer 3): standalone → threaded under its own Started
    message; folded child → compact "Still firing" reply under the anchor's
    message and the child's own Started message is retired. A child whose
    anchor thread is unavailable is placed like a standalone incident, and a
    missing Started message means today's top-level full card.
            
    Returns:
        True if message sent successfully, False otherwise
    """
    try:
        client = get_slack_client_for_user(user_id)
        if not client:
            return False
        
        channel_id = _get_incidents_channel_id(user_id, client)
        if not channel_id:
            logger.error(f"[SlackNotification] Could not find incidents channel for user {user_id}")
            return False
        
        incident_id = incident_data.get('incident_id', 'unknown')
        incident_url = _get_incident_url(incident_id)

        # Recurrence folding is anchored to the incidents channel (that's where
        # the anchor's Started thread lives), so keep folded replies there.
        # Only when the incidents-channel card is enabled — a folded "Still
        # firing" reply is itself a card. When cards are off we skip it and fall
        # through to team-channel routing below.
        if post_primary_card and _post_recurrence_reply(
            client, channel_id, user_id, incident_data, incident_url=incident_url
        ):
            return True
        # Standalone, or a folded child whose anchor thread is unavailable:
        # the full card under this incident's own Started message.

        # Extract incident data (mrkdwn-escaped: titles come from webhooks)
        alert_title, severity, service = escaped_fields(incident_data)
        aurora_summary = incident_data.get('aurora_summary') or 'Analysis in progress...'
        
        # Extract summary section (before "Suggested Next Steps") and format for Slack
        from routes.slack.slack_events_helpers import (
            format_response_for_slack, 
            extract_summary_section,
            get_incident_suggestions,
            build_suggestions_blocks
        )
        summary_only = extract_summary_section(aurora_summary)
        summary_for_slack = format_response_for_slack(summary_only)
        
        # Show the root cause conclusion paragraph (typically the 2nd paragraph)
        # rather than the "what happened" intro paragraph
        if not summary_for_slack:
            summary_for_slack = "Analysis completed. View full report for details."
        else:
            paragraphs = [p.strip() for p in summary_for_slack.split('\n\n') if p.strip()]
            if len(paragraphs) >= 2:
                # Use the 2nd paragraph (root cause conclusion) as it's the most valuable
                summary_for_slack = paragraphs[1]
            elif paragraphs:
                summary_for_slack = paragraphs[0]
            # Truncate if still too long
            if len(summary_for_slack) > 600:
                truncation_point = summary_for_slack.rfind(' ', 0, 600)
                if truncation_point < 200:
                    truncation_point = 600
                summary_for_slack = summary_for_slack[:truncation_point] + "..."
        
        # Get owner information
        owner_name = "user"
        try:
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cursor:
                    set_rls_context(cursor, conn, user_id, log_prefix="[SlackNotification:completed]")
                    cursor.execute(
                        "SELECT email FROM users WHERE id = (SELECT user_id FROM incidents WHERE id = %s)",
                        (incident_id,)
                    )
                    owner_row = cursor.fetchone()
                    if owner_row and owner_row[0]:
                        owner_name = owner_row[0].split('@')[0]
        except Exception as e:
            logger.warning(f"[SlackNotification] Could not fetch owner name: {e}")
        
        # Build Slack message with blocks
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    # Partial findings are still a result; the note below says why.
                    "text": "Initial Analysis" if incident_data.get("unfinished_reason") else "Analysis Complete"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"_Investigation by {owner_name}_"
                },
                "accessory": {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": "View Full Report"
                    },
                    "url": incident_url,
                    "style": "primary"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Alert:* {alert_title}\n*Severity:* {severity}\n*Service:* {service}"
                }
            },
            {
                "type": "divider"
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Root Cause Analysis:*\n{summary_for_slack}"
                }
            },
            {
                "type": "divider"
            }
        ]
        
        # An RCA that stopped early says so plainly and offers to keep going.
        blocks.extend(build_continue_blocks(incident_data))

        # Add the top suggestion (most valuable next step — fixes prioritized)
        try:
            suggestions = get_incident_suggestions(incident_id)
            if suggestions:
                suggestion_blocks = build_suggestions_blocks(incident_id, [suggestions[0]], max_suggestions=1)
                if suggestion_blocks:
                    blocks.extend(suggestion_blocks)
                    logger.info(f"[SlackNotification] Added top suggestion block for incident {incident_id}")
        except Exception as e:
            logger.warning(f"[SlackNotification] Failed to add suggestion block: {e}", exc_info=True)
        
        # Log the blocks for debugging
        logger.debug(f"[SlackNotification] Sending {len(blocks)} blocks to Slack")
        
        # Truncate blocks if exceeding Slack's limit (50 blocks max, use 45 for safety)
        if len(blocks) > SLACK_MAX_BLOCKS - 5:
            logger.warning(f"[SlackNotification] Truncating blocks from {len(blocks)} to {SLACK_MAX_BLOCKS - 5}")
            blocks = blocks[:SLACK_MAX_BLOCKS - 5]
        
        # Post the full structured card to the incidents channel (keeps threading
        # under this incident's Started message, and its escaped title/service).
        # Isolated so a failure here (e.g. Aurora not in the channel) can't stop
        # the team-channel routing below. Skipped entirely when the org's
        # "Investigation Complete" card toggle is off — routing still runs.
        primary_ok = False
        if post_primary_card:
            try:
                primary_ok = _post_incident_card(client, channel_id, user_id, incident_data, kind="completed", blocks=blocks)
            except SlackAPIError as e:
                # not_in_channel → join the incidents channel once and retry.
                if _join_channel_if_needed(client, channel_id, e):
                    try:
                        primary_ok = _post_incident_card(client, channel_id, user_id, incident_data, kind="completed", blocks=blocks)
                    except Exception:
                        logger.exception("[SlackNotification] Primary card retry failed for incident %s "
                                         "in channel %s", incident_id, hash_for_log(channel_id))
                else:
                    logger.error("[SlackNotification] Primary card post failed for incident %s in "
                                 "channel %s: %s", incident_id, hash_for_log(channel_id), sanitize(e))
            except Exception:
                logger.exception("[SlackNotification] Primary card post failed for incident %s in "
                                 "channel %s", incident_id, hash_for_log(channel_id))

        # Team-channel routing is dispatched once per incident from the central
        # notification dispatcher (not here), so Slack-only orgs still get routing
        # when the card toggle is off.
        return primary_ok

    except Exception:
        logger.exception("[SlackNotification] Error sending completed notification for incident %s",
                         incident_data.get("incident_id", "unknown"))
        return False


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


def send_slack_investigation_failed_notification(
    user_id: str,
    incident_data: Dict[str, Any],
    error_message: Optional[str] = None,
) -> bool:
    """
    Send Slack notification when RCA investigation fails.

    Args:
        user_id: User ID
        incident_data: Dictionary containing incident details (same keys as
            the completed notification, including the recurrence-group fields)
        error_message: Optional error description

    Placement follows the completed notification: threaded under the
    incident's own Started message, or a compact failed reply under the
    anchor's message for a folded child.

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

        incident_id = incident_data.get('incident_id', 'unknown')
        incident_url = _get_incident_url(incident_id)

        error_text = error_message or "The investigation encountered an error and could not complete."
        if len(error_text) > 300:
            error_text = error_text[:300] + "..."

        if _post_recurrence_reply(client, channel_id, user_id, incident_data,
                                  incident_url=incident_url, error_text=error_text):
            return True

        alert_title, severity, service = escaped_fields(incident_data)

        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "Investigation Failed"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "_Aurora could not complete this investigation_"
                },
                "accessory": {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": "View Incident"
                    },
                    "url": incident_url,
                    "style": "primary"
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Alert:* {alert_title}\n*Severity:* {severity}\n*Service:* {service}"
                }
            },
            {
                "type": "divider"
            },
            error_block(error_text),
        ]

        return _post_incident_card(client, channel_id, user_id, incident_data, kind="failed", blocks=blocks,
                                   error_text=error_text)

    except Exception:
        logger.exception("[SlackNotification] Error sending failed notification for incident %s",
                         incident_data.get("incident_id", "unknown"))
        return False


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
