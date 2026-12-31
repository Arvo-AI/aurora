"""
Centralized notification dispatcher.

All notification events (investigation start/complete, action start/complete) route
through this module. It handles preference checking, recipient resolution, and dispatch
to enabled channels.

Investigation notifications dispatch to: email, Slack, Google Chat, and (on
completion only) a note on the originating PagerDuty incident.
Action notifications dispatch to: email, Slack.

Callers (task.py, summarization.py) make a single one-line call and remain unaware
of which channels are enabled.
"""

import json
import logging
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from services.actions.alert_scan_action import NAME as ALERT_SCAN_NAME
from utils.auth.stateless_auth import (
    get_credentials_from_db,
    get_org_id_for_user,
    get_org_preference,
    get_user_preference,
    set_rls_context,
)
from utils.db.connection_pool import db_pool
from utils.notifications.slack_alert_match import SOURCE_REPLY_PREFERENCES

logger = logging.getLogger(__name__)

_UNKNOWN_ACTION = "Unknown Action"


def _get_org_email_recipients(org_id: str, user_id: str) -> list:
    """Fetch verified and enabled email recipients for an org."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[Dispatcher:Emails]")
                cursor.execute(
                    """
                    SELECT email FROM rca_notification_emails
                    WHERE org_id = %s AND is_verified = TRUE AND is_enabled = TRUE
                    ORDER BY verified_at ASC
                    """,
                    (org_id,),
                )
                return [row[0] for row in cursor.fetchall()]
    except Exception:
        logger.exception(f"[Dispatcher] Failed to fetch email recipients for org {org_id}")
        return []


def _has_slack_connected(user_id: str) -> bool:
    """Check if user has a valid Slack client."""
    try:
        from connectors.slack_connector.client import get_slack_client_for_user
        return get_slack_client_for_user(user_id) is not None
    except Exception:
        return False


def _has_teams_connected(user_id: str) -> bool:
    try:
        from chat.backend.agent.tools.teams_tool import is_teams_connected
        return is_teams_connected(user_id)
    except Exception:
        logger.debug("[Dispatcher] Teams connection check failed", exc_info=True)
        return False


def _has_google_chat_connected(user_id: str) -> bool:
    """Check if user's org has Google Chat connected with a service account."""
    try:
        from connectors.google_chat_connector.client import get_chat_app_client
        config = get_credentials_from_db(user_id, "google_chat")
        if not config or not config.get("incidents_space_name"):
            return False
        return get_chat_app_client() is not None
    except Exception:
        return False


def _monitor_of(cursor: Any, incident_id: str, source_type: Optional[str]) -> Optional[Dict[str, Any]]:
    """The monitor that opened this incident (monitor_incidents.monitor_of), or None.

    Only an incident a monitor opened (source "monitor") is looked up. A failed
    lookup is None, so the incident is treated as any other.
    """
    if source_type != 'monitor':
        return None
    try:
        from services.actions.monitor_incidents import monitor_of
        return monitor_of(cursor, incident_id)
    except Exception:
        logger.warning("[Dispatcher] Could not tell whether a monitor opened incident %s", incident_id, exc_info=True)
        return None


def _get_incident_data(incident_id: str, user_id: str) -> Optional[Dict[str, Any]]:
    """Fetch incident data from database.

    Also carries the recurrence-group context Slack threading (dedup layer 3)
    needs: the anchor's Slack ts/title, this incident's position in its
    group and when the group last fired. Group membership mirrors
    _group_is_stale (recurrence_fold.py) and the detail-view occurrences
    query (pointer-only; 'merged' cannot occur inside a group — the fold
    rejects merged members and the status has no writer left); ordering
    mirrors lastFire in the client so "occurrence N" agrees with the UI. The
    group always contains the incident itself, so a standalone incident gets
    recurrence_of=None, occurrence_number=1, group_size=1.
    """
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[Dispatcher:GetIncident]")
                cursor.execute(
                    """
                    WITH me AS (
                        SELECT COALESCE(recurrence_of_incident_id, id) AS root_id
                        FROM incidents WHERE id = %s
                    ),
                    grp AS (
                        SELECT g.id,
                               ROW_NUMBER() OVER (
                                   ORDER BY COALESCE(g.alert_fired_at, g.started_at), g.started_at, g.id
                               ) AS occurrence_number,
                               COUNT(*) OVER () AS group_size,
                               MAX(COALESCE(g.alert_fired_at, g.started_at)) OVER () AS last_fired_at
                        FROM incidents g
                        JOIN me ON g.id = me.root_id OR g.recurrence_of_incident_id = me.root_id
                    )
                    SELECT i.id, i.user_id, i.source_type, i.status, i.severity, i.alert_title,
                           i.alert_service, i.aurora_status, i.aurora_summary, i.started_at,
                           i.analyzed_at, i.created_at, i.slack_message_ts, i.google_chat_message_name,
                           i.recurrence_of_incident_id, anchor.slack_message_ts, anchor.alert_title,
                           grp.occurrence_number, grp.group_size, grp.last_fired_at,
                           i.alert_metadata, i.pagerduty_note_id,
                           i.incidentio_update_id, i.source_alert_id, i.servicenow_note_id,
                           i.rca_unfinished_reason, i.rca_continuations,
                           i.slack_incident_channel, i.alert_fired_at
                    FROM incidents i
                    LEFT JOIN incidents anchor ON anchor.id = i.recurrence_of_incident_id
                    JOIN grp ON grp.id = i.id
                    WHERE i.id = %s
                    """,
                    (incident_id, incident_id),
                )
                result = cursor.fetchone()
                if result:
                    monitor = _monitor_of(cursor, str(result[0]), result[2])
                    alert_metadata = result[20] or {}
                    if isinstance(alert_metadata, str):
                        try:
                            alert_metadata = json.loads(alert_metadata)
                        except (ValueError, TypeError):
                            alert_metadata = {}
                    return {
                        'incident_id': str(result[0]),
                        'user_id': result[1],
                        'source_type': result[2],
                        'status': result[3],
                        'severity': result[4] or 'unknown',
                        'alert_title': result[5] or 'Unknown Alert',
                        'service': result[6] or 'unknown',
                        'aurora_status': result[7],
                        'aurora_summary': result[8],
                        'started_at': result[9],
                        'analyzed_at': result[10],
                        'created_at': result[11],
                        'slack_message_ts': result[12],
                        'google_chat_message_name': result[13],
                        'recurrence_of': str(result[14]) if result[14] else None,
                        'anchor_slack_message_ts': result[15],
                        'anchor_alert_title': result[16],
                        'occurrence_number': int(result[17]),
                        'group_size': int(result[18]),
                        'group_last_fired_at': result[19],
                        'alert_metadata': alert_metadata,
                        'pagerduty_note_id': result[21],
                        'incidentio_update_id': result[22],
                        'source_alert_id': result[23],
                        'servicenow_note_id': result[24],
                        'unfinished_reason': result[25],
                        'continuations': result[26] or 0,
                        'slack_incident_channel': result[27],
                        'alert_fired_at': result[28],
                        'monitor': monitor,
                    }
        return None
    except Exception:
        logger.exception(f"[Dispatcher] Error fetching incident {incident_id}")
        return None


def _enrich_incident_summary(incident_data: Dict[str, Any], session_id: str, user_id: str) -> None:
    """If aurora_summary is missing, extract it from the chat session's last message."""
    if incident_data.get('aurora_summary'):
        return
    try:
        from routes.slack.slack_events_helpers import extract_summary_section
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[Dispatcher:EnrichSummary]")
                cursor.execute(
                    "SELECT messages FROM chat_sessions WHERE id = %s",
                    (session_id,),
                )
                row = cursor.fetchone()
                if not row or not row[0]:
                    return
                messages = row[0]
                if isinstance(messages, str):
                    messages = json.loads(messages)
                for msg in reversed(messages):
                    if msg.get('sender') not in ('bot', 'assistant'):
                        continue
                    last_message = msg.get('text') or msg.get('content')
                    if last_message:
                        incident_data['aurora_summary'] = extract_summary_section(last_message)
                    break
    except Exception as e:
        logger.warning(f"[Dispatcher] Failed to enrich summary: {e}")


def _fetch_action_run_details(run_id: str, user_id: str) -> tuple:
    """Fetch action name and started_at from action_runs. Returns (name, started_at)."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[Dispatcher:ActionData]")
                cur.execute(
                    """SELECT a.name, ar.started_at
                       FROM action_runs ar
                       JOIN actions a ON a.id = ar.action_id
                       WHERE ar.id = %s""",
                    (run_id,),
                )
                row = cur.fetchone()
                if not row:
                    return _UNKNOWN_ACTION, None
                started = row[1]
                if started and not started.tzinfo:
                    started = started.replace(tzinfo=timezone.utc)
                elif started:
                    started = started.astimezone(timezone.utc)
                return row[0], started
    except Exception as e:
        logger.warning("[Dispatcher] Failed to fetch action run details: %s", e)
    return _UNKNOWN_ACTION, None


def _fetch_last_bot_message(session_id: str, user_id: str) -> Optional[str]:
    """Fetch the last bot message text from a chat session."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[Dispatcher:ActionResult]")
                cur.execute(
                    "SELECT messages FROM chat_sessions WHERE id = %s",
                    (session_id,),
                )
                row = cur.fetchone()
                if not row or not row[0]:
                    return None
                messages = row[0] if isinstance(row[0], list) else json.loads(row[0])
                for msg in reversed(messages):
                    if msg.get('sender') == 'bot' and msg.get('text'):
                        return msg['text']
    except Exception as e:
        logger.warning("[Dispatcher] Failed to fetch action result summary: %s", e)
    return None


def _get_action_data(user_id: str, trigger_metadata: Dict[str, Any], session_id: str,
                     status: str = 'running', error_message: Optional[str] = None) -> Dict[str, Any]:
    """Build action data dict from trigger metadata and optional DB lookup."""
    run_id = trigger_metadata.get('run_id')
    action_name = _UNKNOWN_ACTION
    result_summary = None
    started_at = None

    if run_id:
        action_name, started_at = _fetch_action_run_details(run_id, user_id)

    if session_id and status == 'success' and not error_message:
        last_bot_text = _fetch_last_bot_message(session_id, user_id)
        if last_bot_text and action_name == ALERT_SCAN_NAME:
            from utils.notifications.text_service import reply_text
            result_summary = reply_text(last_bot_text, session_id)  # already written for the people who read it
        elif last_bot_text:
            result_summary = _summarize_action_result(action_name, last_bot_text, user_id)

    return {
        'action_name': action_name,
        'result_summary': result_summary,
        'run_id': run_id,
        'status': status,
        'error': error_message,
        'started_at': started_at,
        'completed_at': datetime.now(timezone.utc) if status != 'running' else None,
        'session_id': session_id,
    }


def _summarize_action_result(action_name: str, bot_response: str, user_id: str) -> Optional[str]:
    """Summarize an action's output into key results using a lightweight LLM call."""
    try:
        from langchain_core.messages import HumanMessage
        from chat.backend.agent.providers import create_chat_model
        from chat.backend.agent.llm import ModelConfig
        from chat.backend.agent.utils.llm_usage_tracker import tracked_invoke

        truncated_response = bot_response[:4000]

        prompt = f"""Summarize the outcome of action "{action_name}" in ONE short sentence. State counts and status, not specifics.

Example: "Found 5 critical vulnerabilities across 3 services" or "2 active EC2 instances in us-east-1, both healthy"

Response:
{truncated_response}

One-line summary:"""

        llm = create_chat_model(
            ModelConfig.INCIDENT_REPORT_SUMMARIZATION_MODEL,
            temperature=0.1,
            streaming=False,
            request_timeout=25,
        )

        response = tracked_invoke(
            llm,
            [HumanMessage(content=prompt)],
            user_id=user_id,
            session_id=None,
            model_name=ModelConfig.INCIDENT_REPORT_SUMMARIZATION_MODEL,
            request_type="action_result_summary",
        )

        if response and response.content:
            from chat.backend.agent.utils.message_content import extract_text_from_content
            summary = " ".join(extract_text_from_content(response.content).split())
            if summary:
                return summary[:300]
        return None

    except Exception as e:
        logger.warning("[Dispatcher] Failed to summarize action result: %s", e)
        return None


def _store_start_message_info(run_id: str, msg_info: Dict[str, str], user_id: str) -> None:
    """Store the Slack started message ts/channel in action_runs.trigger_context."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[Dispatcher:StoreStartMsg]")
                cur.execute(
                    """UPDATE action_runs
                       SET trigger_context = COALESCE(trigger_context, '{}'::jsonb)
                           || %s::jsonb
                       WHERE id = %s""",
                    (json.dumps({
                        'slack_start_message_ts': msg_info['ts'],
                        'slack_start_message_channel': msg_info['channel_id'],
                    }), run_id),
                )
            conn.commit()
    except Exception as e:
        logger.warning("[Dispatcher] Failed to store start message info: %s", e)


def _get_start_message_info(run_id: str, user_id: str) -> Optional[Dict[str, str]]:
    """Retrieve the stored Slack started message ts/channel from action_runs."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[Dispatcher:GetStartMsg]")
                cur.execute(
                    "SELECT trigger_context FROM action_runs WHERE id = %s",
                    (run_id,),
                )
                row = cur.fetchone()
                if row and row[0]:
                    ctx = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    ts = ctx.get('slack_start_message_ts')
                    channel = ctx.get('slack_start_message_channel')
                    if ts:
                        return {'ts': ts, 'channel_id': channel}
        return None
    except Exception as e:
        logger.warning("[Dispatcher] Failed to get start message info: %s", e)
        return None


def _send_emails(org_id: str, user_id: str, send_fn_name: str, payload: Any) -> None:
    """Send notification emails to all verified recipients for the org."""
    recipients = _get_org_email_recipients(org_id, user_id)
    if not recipients:
        return
    from utils.notifications.email_service import get_email_service
    email_service = get_email_service()
    send_fn = getattr(email_service, send_fn_name)
    for recipient in recipients:
        try:
            send_fn(recipient, payload)
        except Exception as e:
            logger.warning(f"[Dispatcher] Email dispatch failed: {e}")


# Seconds one notification may spend texting. The other channels wait behind it.
_TEXT_BATCH_SECONDS = 20
# Numbers texted at the same time. One slow send then holds up nobody else.
_TEXT_WORKERS = 16


def _send_texts(org_id: str, body: str, awake: Optional[Callable[[Optional[str]], bool]] = None) -> int:
    """Text *body* to the org's confirmed phone numbers.

    With *awake*, only to the numbers whose owner it says may be texted now:
    it is asked with each owner's timezone (None when they saved none).

    Returns how many numbers were reached: sends Linq accepted, plus any still
    in flight when the time ran out. Those may yet be accepted, so a caller
    that sends again when nobody was reached must not take them for refused.

    Nothing happens when texting is not set up on this install, or when nobody
    in the organization added a number: adding one is how an organization
    switches texts on.
    """
    try:
        from utils.notifications import text_service

        if not text_service.is_text_configured():
            return 0
        return send_text_to_numbers(_text_recipients(org_id, awake), body)
    except Exception:
        logger.exception("[Dispatcher] Text dispatch failed")
        return 0


def send_text_to_numbers(phones: List[str], body: str) -> int:
    """Text *body* to these numbers. Returns how many were reached, counted as in ``_send_texts``."""
    try:
        from utils.notifications import text_service

        if not phones or not text_service.is_text_configured():
            return 0
        # All at once: sent one after another, three slow sends used up the whole
        # allowance and everyone after them got nothing.
        pool = ThreadPoolExecutor(max_workers=min(len(phones), _TEXT_WORKERS), thread_name_prefix="text-send")
        try:
            sends = [pool.submit(_send_notice, phone, body) for phone in phones]
            done, late = wait(sends, timeout=_TEXT_BATCH_SECONDS)
        finally:
            # Does not wait: a send still in flight finishes by itself, one not yet started is dropped.
            pool.shutdown(wait=False, cancel_futures=True)
        in_flight = sum(1 for send in late if not send.cancelled())
        if late:
            logger.warning(
                "[Dispatcher] Text dispatch ran out of time: %d of %d numbers not done (%d still sending)",
                len(late), len(phones), in_flight,
            )
        return sum(1 for send in done if send.exception() is None and send.result()) + in_flight
    except Exception:
        logger.exception("[Dispatcher] Text dispatch failed")
        return 0


def _send_notice(phone: str, body: str) -> bool:
    """Text one notice, and keep it for the question it may lead to."""
    from utils.notifications import text_recipients, text_service

    sent = text_service.send_text(phone, body)
    owner = sent and text_recipients.find_sender(phone)
    if owner:
        text_recipients.remember(text_recipients.notice_key(owner, phone), body, 86400)
    return sent


def _text_recipients(org_id: str, awake: Optional[Callable[[Optional[str]], bool]] = None) -> List[str]:
    """The org's confirmed numbers; with *awake*, those whose owner may be texted now."""
    from utils.notifications.text_recipients import org_recipients_with_timezone

    return [
        phone for phone, timezone_name in org_recipients_with_timezone(org_id)
        if awake is None or awake(timezone_name)
    ]


def _text_incident(org_id: str, builder: str, incident_data: Dict[str, Any], choose: bool = False) -> bool:
    """Text the org about an incident. Whatever goes wrong here stays here.

    With *choose* and two or more people who can be texted, the text is not
    sent here: it is held for the routing run, which texts the people the
    incident concerns (``utils.notifications.text_routing``). True then, and
    the caller must start that run or call ``text_routing.finish``.
    """
    try:
        if not _texts_on(org_id):
            return False
        from utils.notifications import text_service
        body = getattr(text_service, builder)(incident_data)
        if choose and text_service.is_text_configured():
            from utils.notifications import text_routing
            if text_routing.park(org_id, incident_data.get('incident_id'), body):
                return True
        _send_texts(org_id, body)
    except Exception:
        logger.exception("[Dispatcher] Incident text failed")
    return False


def _texts_on(org_id: str, also: Optional[str] = None) -> bool:
    """Whether the org's texts switch is on, and *also* its second switch when one is named.

    A switch nobody has touched is on. A switch that cannot be read raises
    (strict), and every caller then skips the text: an organization that turned
    texts off must not get one because the lookup failed.
    """
    if not get_org_preference(org_id, 'rca_text_notifications', default=True, strict=True):
        return False
    return bool(get_org_preference(org_id, also, default=True, strict=True)) if also else True


def worth_a_look_texts_wanted(org_id: str, awake: Optional[Callable[[Optional[str]], bool]] = None) -> bool:
    """Whether a Dynamic alerting notice would reach anyone in *org_id* by text right now.

    *awake* is the quiet-hours rule, as in notify_worth_a_look.
    """
    try:
        from utils.notifications import text_service

        return (
            text_service.is_text_configured()
            and _texts_on(org_id, 'rca_text_dynamic_alerting')
            and bool(_text_recipients(org_id, awake))
        )
    except Exception:
        logger.exception("[Dispatcher] Could not tell whether worth-a-look texts are wanted")
        return False


def notify_worth_a_look(org_id: str, candidate: Dict[str, Any],
                        awake: Optional[Callable[[Optional[str]], bool]] = None) -> int:
    """Dynamic alerting: text that something is worth a look. Returns how many numbers got it.

    Its own channel: it goes out whether or not the organization has Slack.
    This notice is not urgent, so it keeps to each person's own daytime:
    *awake* is asked with the timezone of a number's owner and says whether
    that person may be texted now. An incident text has no such rule.
    """
    try:
        if not _texts_on(org_id, 'rca_text_dynamic_alerting'):
            return 0
        from utils.notifications.text_service import worth_a_look_text
        return _send_texts(org_id, worth_a_look_text(candidate), awake)
    except Exception:
        logger.exception("[Dispatcher] Worth-a-look text failed")
        return 0


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _queue_slack_started_notice(user_id: str, org_id: str, incident_id: str, incident_data: Dict[str, Any]) -> None:
    """Slack hears about a start only in the channel incident.io opened for this
    incident: the people working it see that an investigation is already running."""
    if incident_data.get('source_type') != 'incidentio' or not _has_slack_connected(user_id):
        return
    if not get_org_preference(org_id, 'slack_incident_channel_announcements', default=False):
        return  # off unless the workspace turned it on (Slack manage page)
    try:
        from tasks.slack_source_reply import queue_started_notice
        queue_started_notice(user_id, incident_id)
    except Exception:
        logger.exception("[Dispatcher] Could not queue the Slack started notice")


def notify_investigation_started(user_id: str, incident_id: str) -> None:
    """Send notifications for investigation started event across all enabled channels."""
    try:
        org_id = get_org_id_for_user(user_id)
        if not org_id:
            return

        incident_data = _get_incident_data(incident_id, user_id)
        if not incident_data:
            logger.error(f"[Dispatcher] Incident {incident_id} not found for started notification")
            return

        # --- Email ---
        email_general = bool(get_org_preference(org_id, 'rca_email_notifications', default=False))
        email_start = bool(get_org_preference(org_id, 'rca_email_start_notifications', default=False))
        if email_general and email_start:
            _send_emails(org_id, user_id, 'send_investigation_started_email', incident_data)

        _queue_slack_started_notice(user_id, org_id, incident_id, incident_data)

        # --- Google Chat ---
        google_chat_enabled = bool(get_org_preference(org_id, 'google_chat_investigation_notifications', default=True))
        if google_chat_enabled and _has_google_chat_connected(user_id):
            try:
                from utils.notifications.google_chat_notification_service import (
                    send_google_chat_investigation_started_notification,
                )
                send_google_chat_investigation_started_notification(user_id, incident_data)
            except Exception:
                logger.exception("[Dispatcher] Google Chat started notification failed")

        # --- Microsoft Teams ---
        teams_enabled = bool(get_org_preference(org_id, 'teams_investigation_start_notifications', default=True))
        if teams_enabled and _has_teams_connected(user_id):
            try:
                from utils.notifications.teams_notification_service import (
                    send_teams_investigation_started_notification,
                )
                send_teams_investigation_started_notification(user_id, incident_data)
            except Exception:
                logger.exception("[Dispatcher] Teams started notification failed")

    except Exception:
        logger.exception("[Dispatcher] Error in notify_investigation_started")


def notify_investigation_completed(user_id: str, incident_id: str, session_id: Optional[str] = None,
                                   refresh_only: bool = False) -> None:
    """Send notifications for investigation completed event across all enabled channels.

    refresh_only: the completion was already announced (a follow-up chat
    re-summarized the incident): no email and no announcement. The Google Chat
    card, which is edited in place, is refreshed to match the summary, and the
    RCA Aurora posted in an incident's own Slack channel is posted again when
    its root cause or fix changed (tasks.slack_source_reply.queue_rca_update).
    """
    # Whether the text is held for the routing run at the end (see _text_incident),
    # and whether the finding laptops are told about is (see _hold_laptop_finding).
    text_parked = False
    laptop_parked = False
    from utils.notifications import person_alerts
    try:
        org_id = get_org_id_for_user(user_id)
        if not org_id:
            return

        incident_data = _get_incident_data(incident_id, user_id)
        if not incident_data:
            logger.error(f"[Dispatcher] Incident {incident_id} not found for completed notification")
            return

        if session_id:
            _enrich_incident_summary(incident_data, session_id, user_id)

        # A partial report (the RCA stopped before it finished) updates the
        # cards people watch, but is not a conclusion: nothing is posted back
        # to the source incident or routed to team channels until it finishes.
        concluded = not incident_data.get('unfinished_reason')

        # --- Email ---
        email_enabled = bool(get_org_preference(org_id, 'rca_email_notifications', default=False))
        if email_enabled and not refresh_only:
            _send_emails(org_id, user_id, 'send_investigation_completed_email', incident_data)

        # --- Text messages --- (a partial report is not a conclusion: no text for it)
        # With several people to choose between, the routing run at the end of
        # this function sends it, to the people the incident concerns.
        # Not when the most likely person was told that it broke: they hear the cause below.
        if concluded and not refresh_only:
            text_parked = not person_alerts.has_alert(user_id, incident_id) and _text_incident(
                org_id, 'investigation_completed_text', incident_data, choose=True)
            laptop_parked = _hold_laptop_finding(user_id, org_id, incident_id)
            if incident_data.get('monitor'):
                # The person who set up the monitor, when it asks for that (monitor_notice.py).
                try:
                    from utils.notifications import monitor_notice
                    told = monitor_notice.concluded(user_id, incident_data)
                    # The routing run mentions the maker unless the cause reached them.
                    incident_data['monitor'] = {**incident_data['monitor'], 'maker_told': told}
                except Exception:
                    logger.exception("[Dispatcher] Could not send the monitor's maker the cause")

        # The completed RCA belongs in the original alert thread when one can be matched.
        # A follow-up's report goes there again when it changed what was posted.
        if _has_slack_connected(user_id):
            reply_pref = SOURCE_REPLY_PREFERENCES.get(incident_data.get("source_type"))
            if concluded and reply_pref:
                try:
                    if (get_org_preference(org_id, "slack_investigation_complete_notifications", default=True)
                            and get_org_preference(org_id, reply_pref, default=True)):
                        from tasks import slack_source_reply
                        queue = slack_source_reply.queue_rca_update if refresh_only else slack_source_reply.queue_source_reply
                        queue(user_id, incident_id)
                except Exception:
                    logger.exception("[Dispatcher] Could not queue the Slack RCA reply")
            if not refresh_only:
                _finish_continue_notice(user_id, incident_data)

        # --- Microsoft Teams ---
        teams_card_enabled = bool(get_org_preference(org_id, 'teams_investigation_complete_notifications', default=True))
        if not refresh_only and _has_teams_connected(user_id):
            try:
                from utils.notifications.teams_notification_service import (
                    send_teams_investigation_completed_notification,
                )
                send_teams_investigation_completed_notification(
                    user_id, incident_data, post_primary_card=teams_card_enabled,
                )
            except Exception:
                logger.exception("[Dispatcher] Teams completed notification failed")

        # --- Google Chat --- (edited in place: a refresh needs an existing card)
        google_chat_enabled = bool(get_org_preference(org_id, 'google_chat_investigation_notifications', default=True))
        if refresh_only and not incident_data.get('google_chat_message_name'):
            google_chat_enabled = False
        if google_chat_enabled and _has_google_chat_connected(user_id):
            try:
                from utils.notifications.google_chat_notification_service import (
                    send_google_chat_investigation_completed_notification,
                )
                send_google_chat_investigation_completed_notification(
                    user_id, incident_data, allow_new_message=not refresh_only,
                )
            except Exception:
                logger.exception("[Dispatcher] Google Chat completed notification failed")

        # --- PagerDuty note --- (completion only, once; opt-in per org; a folded
        # recurrence gets a short note pointing at its anchor instead of the RCA;
        # the service itself checks the stored credentials can write, default-deny)
        pd_enabled = bool(get_org_preference(org_id, 'pagerduty_incident_notes', default=False))
        if pd_enabled and concluded and not refresh_only:
            try:
                from utils.notifications.pagerduty_notification_service import send_pagerduty_incident_note
                send_pagerduty_incident_note(user_id, incident_data)
            except Exception:
                logger.exception("[Dispatcher] PagerDuty note failed")

        # --- incident.io update --- (completion only, once per incident; recurrences
        # post too since each is a distinct incident.io incident. The post-back
        # toggle is the one on the incident.io connector page, stored org-wide
        # with the other incident.io RCA settings)
        if (not refresh_only and concluded and incident_data.get('source_type') == 'incidentio'
                and bool(get_user_preference(user_id, 'incidentio_postback_enabled', default=False))):
            try:
                from utils.notifications.incidentio_notification_service import send_incidentio_incident_update
                send_incidentio_incident_update(user_id, incident_data)
            except Exception:
                logger.exception("[Dispatcher] incident.io update failed")

        # --- ServiceNow work note --- (completion only, anchors only, once; opt-in
        # per user on the ServiceNow connector page; the service checks the stored
        # credentials can still write)
        if not refresh_only and concluded and incident_data.get('source_type') == 'servicenow':
            try:
                from routes.servicenow.tasks import work_notes_enabled as _sn_work_notes_enabled
                from utils.notifications.servicenow_notification_service import send_servicenow_work_note
                if _sn_work_notes_enabled(user_id):
                    send_servicenow_work_note(user_id, incident_data)
            except Exception:
                logger.exception("[Dispatcher] ServiceNow work note failed")

        # --- Team routing (once per incident: any connected chat platform, and
        # who gets the text and whose laptop is told when those were held above) ---
        if not refresh_only and concluded and (
                text_parked or laptop_parked
                or _has_slack_connected(user_id) or _has_teams_connected(user_id)):
            routing = False
            try:
                from utils.notifications.team_routing import trigger_team_routing_agent
                routing = trigger_team_routing_agent(
                    user_id, incident_data, text_people=text_parked, laptop_people=laptop_parked)
            except Exception:
                logger.exception("[Dispatcher] Team routing dispatch failed")
            if text_parked and not routing:
                _release_parked_text(incident_id)
            if laptop_parked and not routing:
                _release_laptop_finding(user_id, incident_id)

        # Last: it can take a while, and nothing above may wait for it.
        if not refresh_only:
            person_alerts.concluded(user_id, incident_data)

    except Exception:
        logger.exception("[Dispatcher] Error in notify_investigation_completed")
        # Whatever stopped this function, a text held for the routing run must still go out.
        if text_parked:
            _release_parked_text(incident_id)
        if laptop_parked:
            _release_laptop_finding(user_id, incident_id)


def _hold_laptop_finding(user_id: str, org_id: str, incident_id: str) -> bool:
    """Hold the finding laptops are told about for the routing run. Whatever goes wrong here stays here.

    True when the org has two or more people with a laptop to choose between
    (``services.laptop.finding_routes``): the caller must then start that run
    or call ``_release_laptop_finding``.
    """
    try:
        from services.laptop import finding_routes, runner_enabled
        return runner_enabled() and finding_routes.open_choice(user_id, org_id, incident_id)
    except Exception:
        logger.exception("[Dispatcher] Could not hold the laptop finding")
        return False


def _release_laptop_finding(user_id: str, incident_id: str) -> None:
    """No routing run will choose whose laptop is told: every laptop is."""
    try:
        from services.laptop import finding_routes
        finding_routes.finish(user_id, incident_id)
    except Exception:
        logger.exception("[Dispatcher] Could not release the laptop finding")


def _release_parked_text(incident_id: str) -> None:
    """No routing run will choose who gets the held text: it goes to everyone."""
    try:
        from utils.notifications import text_routing
        text_routing.finish(incident_id)
    except Exception:
        logger.exception("[Dispatcher] Could not release the held text")


def _finish_continue_notice(user_id: str, incident_data: Dict[str, Any], failed: bool = False) -> None:
    """A continuation started from Slack: say in its thread notice how it ended."""
    try:
        from utils.notifications.slack_notification_service import finish_continue_notice
        finish_continue_notice(user_id, incident_data, failed=failed)
    except Exception:
        logger.exception("[Dispatcher] Could not update the continuation notice")


def notify_investigation_failed(user_id: str, incident_id: str, error_message: Optional[str] = None) -> None:
    """Send notifications for investigation failed event across all enabled channels."""
    from utils.notifications import person_alerts
    try:
        org_id = get_org_id_for_user(user_id)
        if not org_id:
            return

        incident_data = _get_incident_data(incident_id, user_id)
        if not incident_data:
            logger.error(f"[Dispatcher] Incident {incident_id} not found for failed notification")
            return

        if _has_slack_connected(user_id):
            _finish_continue_notice(user_id, incident_data, failed=True)

        teams_enabled = bool(get_org_preference(org_id, 'teams_investigation_complete_notifications', default=True))
        if teams_enabled and _has_teams_connected(user_id):
            try:
                from utils.notifications.teams_notification_service import (
                    send_teams_investigation_failed_notification,
                )
                send_teams_investigation_failed_notification(user_id, incident_data, error_message=error_message)
            except Exception:
                logger.exception("[Dispatcher] Teams failed notification failed")

        person_alerts.concluded(user_id, incident_data, failed=True)

    except Exception:
        logger.exception("[Dispatcher] Error in notify_investigation_failed")


def _quiet_monitor_run(trigger_metadata: Optional[Dict[str, Any]], status: str = 'success') -> bool:
    """A monitor's runs post no cards: a monitor tells people through the incident it opens.

    A run that failed still reports it, as before monitors were quiet: a monitor that
    cannot run opens no incident, and would otherwise fail unseen.
    """
    return bool(trigger_metadata and trigger_metadata.get('monitor')) and status == 'success'


def notify_action_started(user_id: str, trigger_metadata: Dict[str, Any], session_id: str) -> None:
    """Send notifications for action started event to email and Slack."""
    if _quiet_monitor_run(trigger_metadata):
        return
    try:
        org_id = get_org_id_for_user(user_id)
        if not org_id:
            return

        action_data = _get_action_data(user_id, trigger_metadata, session_id, status='running')

        # --- Email ---
        email_enabled = bool(get_org_preference(org_id, 'action_email_start_notifications', default=False))
        if email_enabled:
            _send_emails(org_id, user_id, 'send_action_started_email', action_data)

        # --- Slack ---
        slack_enabled = bool(get_org_preference(org_id, 'slack_action_start_notifications', default=True))
        if slack_enabled and _has_slack_connected(user_id):
            try:
                from utils.notifications.slack_notification_service import (
                    send_slack_action_started_notification,
                )
                msg_info = send_slack_action_started_notification(user_id, action_data)
                # Store the message ts so we can delete it when the action completes
                if msg_info and trigger_metadata.get('run_id'):
                    _store_start_message_info(trigger_metadata['run_id'], msg_info, user_id)
            except Exception:
                logger.exception("[Dispatcher] Slack action started notification failed")

        teams_enabled = bool(get_org_preference(org_id, 'teams_action_start_notifications', default=True))
        if teams_enabled and _has_teams_connected(user_id):
            try:
                from utils.notifications.teams_notification_service import (
                    send_teams_action_started_notification,
                )
                send_teams_action_started_notification(user_id, action_data)
            except Exception:
                logger.exception("[Dispatcher] Teams action started notification failed")

    except Exception:
        logger.exception("[Dispatcher] Error in notify_action_started")


def notify_action_completed(user_id: str, trigger_metadata: Dict[str, Any], session_id: str,
                            status: str = 'success', error_message: Optional[str] = None) -> None:
    """Send notifications for action completed event to email and Slack."""
    if _quiet_monitor_run(trigger_metadata, status):
        return
    try:
        org_id = get_org_id_for_user(user_id)
        if not org_id:
            return

        action_data = _get_action_data(user_id, trigger_metadata, session_id, status=status, error_message=error_message)

        # Retrieve the stored start message info for deletion
        run_id = trigger_metadata.get('run_id')
        if run_id:
            start_msg_info = _get_start_message_info(run_id, user_id)
            if start_msg_info:
                action_data['start_message_ts'] = start_msg_info['ts']
                action_data['start_message_channel'] = start_msg_info.get('channel_id')

        # --- Email ---
        email_enabled = bool(get_org_preference(org_id, 'action_email_notifications', default=False))
        if email_enabled:
            _send_emails(org_id, user_id, 'send_action_completed_email', action_data)

        # --- Slack ---
        slack_enabled = bool(get_org_preference(org_id, 'slack_action_complete_notifications', default=True))
        if slack_enabled and _has_slack_connected(user_id):
            try:
                from utils.notifications.slack_notification_service import (
                    send_slack_action_completed_notification,
                )
                send_slack_action_completed_notification(user_id, action_data)
            except Exception:
                logger.exception("[Dispatcher] Slack action completed notification failed")

        teams_enabled = bool(get_org_preference(org_id, 'teams_action_complete_notifications', default=True))
        if teams_enabled and _has_teams_connected(user_id):
            try:
                from utils.notifications.teams_notification_service import (
                    send_teams_action_completed_notification,
                )
                send_teams_action_completed_notification(user_id, action_data)
            except Exception:
                logger.exception("[Dispatcher] Teams action completed notification failed")

    except Exception:
        logger.exception("[Dispatcher] Error in notify_action_completed")
