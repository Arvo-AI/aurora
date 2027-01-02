"""
Slack Events API handler for Aurora.
Handles incoming messages with @Aurora mentions.
"""

import logging
import json
import os
from flask import Blueprint, request, jsonify
from connectors.slack_connector.client import get_slack_client_for_user, SlackClient
from utils.db.connection_pool import db_pool
from routes.slack.slack_events_helpers import (
    verify_slack_signature,
    get_user_id_from_slack_team,
    get_thread_messages,
    get_channel_context_with_threads,
    get_session_from_thread,
    get_incident_by_slack_message,
    get_latest_dm_session,
    link_dm_thread,
    send_message_to_aurora,
    format_asked_by,
    mention_bot_ids,
    strip_bot_mentions,
    describe_slack_sender,
    admit_slack_sender,
    aurora_user_for_slack_sender,
)
from utils.secrets.secret_ref_utils import get_user_token_data
from chat.background.task import run_background_chat
from utils.notifications.slack_notification_service import CONTINUE_ACTION_PREFIX
from utils.auth.stateless_auth import set_rls_context
from utils.log_sanitizer import sanitize
from routes.slack.slack_onboarding import (
    DEMO_ACTION_ID,
    LINK_ACTION_PREFIX,
    is_demo_request,
    publish_home_task,
    run_demo_incident_task,
)

logger = logging.getLogger(__name__)

slack_events_bp = Blueprint("slack_events", __name__)

# Get frontend URL from environment
FRONTEND_URL = os.getenv("FRONTEND_URL")

# action_id prefix for the Dismiss button on right-sizing recommendation cards.
# The bare recommendation UUID also travels in the button's `value`; the
# action_id is what the dispatcher matches on.
_HPA_VPA_DISMISS_PREFIX = "hpa_vpa_dismiss_"

# Slack expects an interaction response within ~3s. The dismissal transition is
# already committed before this call, so a timeout only costs the automatic PR
# close (surfaced on the card as "could not be closed automatically"), never the
# cooldown. Kept short for that reason; moving the close and card rewrite onto a
# Celery task would remove the constraint entirely and is the better long-term fix.
_GITHUB_CLOSE_TIMEOUT = 5

# The "View PR" button carries a `url`, but Slack still delivers a block_actions
# interaction for url buttons and expects an acknowledgement. It must be matched
# and acked with an EMPTY body: any non-empty `text` in a block_actions response
# replaces the original message, which would wipe the card the user just opened.
_HPA_VPA_VIEW_PR_PREFIX = "hpa_vpa_view_pr_"


def _handle_member_joined(event: dict, team_id: str | None) -> None:
    """Register a channel when Aurora itself is added to it.

    member_joined_channel fires for *every* user joining *any* channel, so we
    act only when the joiner is Aurora's own bot user. Best-effort and fully
    swallowed — a Slack webhook must always return 200 quickly.
    """
    try:
        joined_user = event.get('user')
        channel_id = event.get('channel')
        if not joined_user or not channel_id or not team_id:
            return

        # Resolve the Aurora account that owns this workspace's Slack connection.
        aurora_user_id = get_user_id_from_slack_team(team_id)
        if not aurora_user_id:
            return

        # Only react to Aurora's OWN join. If we stored the bot user id, match on
        # it directly (a positive identity confirmation). Older installs without
        # it fall back to a membership check, which can't distinguish Aurora
        # joining from a human joining a channel Aurora is already in — harmless
        # now that registration is idempotent under membership-as-truth.
        bot_user_id = (get_user_token_data(aurora_user_id, "slack") or {}).get("bot_user_id")
        if bot_user_id:
            # Not Aurora's join — ignore.
            if joined_user != bot_user_id:
                return
        else:
            client = get_slack_client_for_user(aurora_user_id)
            info = client.get_channel_info(channel_id) if client else None
            if not info or not info.get("is_member"):
                logger.debug("member_joined_channel: bot not a member of %s; skipping",
                             sanitize(channel_id))
                return

        from routes.slack.slack_channels import register_single_channel
        register_single_channel(aurora_user_id, channel_id, team_id=team_id)
        # The channel may belong to an incident Aurora is investigating or has investigated.
        from tasks.slack_source_reply import bot_joined_channel
        bot_joined_channel.delay(aurora_user_id, channel_id)
    except Exception:
        logger.warning("Error handling member_joined_channel", exc_info=True)


def _note_channel_message(event: dict, team_id: str | None) -> None:
    """Tell the chat reader a public channel has something new. Never raises."""
    try:
        from services.detection import chat_intake_enabled, chat_signals

        if not chat_intake_enabled() or not team_id or event.get('channel_type') != 'channel':
            return
        if event.get('bot_id') or not event.get('channel'):
            return
        user_id = get_user_id_from_slack_team(team_id)
        if not user_id:
            return
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix="[SlackEvents:message]")
            if org_id:
                chat_signals.note_activity(cursor, org_id, event['channel'],
                                            event.get('thread_ts'), event.get('ts'))
                conn.commit()
    except Exception:
        logger.exception("Failed to note a channel message for the chat reader")


# A person's DM that still carries a subtype: a message with a file attached,
# and a thread reply also sent to the conversation.
_DM_SUBTYPES_FROM_A_PERSON = frozenset({'file_share', 'thread_broadcast'})

# A top-level DM continues the person's last DM chat if it moved this recently.
DM_FOLLOW_UP_WINDOW_MINUTES = 120

def is_direct_message_to_aurora(event: dict) -> bool:
    """A person's new message in a DM with Aurora (delivered with ``message.im``).

    Edits, deletions, joins and every bot message (Aurora's own replies and its
    "Thinking..." updates included) carry another ``subtype`` or a ``bot_id``,
    so they never start a chat.
    """
    subtype = event.get('subtype')
    return (
        event.get('type') == 'message'
        and event.get('channel_type') == 'im'
        and (not subtype or subtype in _DM_SUBTYPES_FROM_A_PERSON)
        and not event.get('bot_id')
        and bool(event.get('user'))
        and bool((event.get('text') or '').strip())
    )


def _intro_text(direct: bool) -> str:
    """What Aurora says to a message with no question in it."""
    # In a DM nobody needs to @mention Aurora, so the examples don't either.
    call = "" if direct else "@Aurora "
    return (
        "Hi! I'm Aurora, your AI SRE assistant.\n\n"
        "You can ask me questions about your infrastructure, incidents, or anything else!\n"
        f"For example: \"{call}my pods are failing in my production cluster. What's going on?\"\n"
        f"New here? Try \"{call}demo\" to watch me work a sample incident."
    )


def process_event_callback(data: dict) -> None:
    """Process a Slack ``event_callback`` payload.

    Transport-agnostic core shared by the HTTP Events API webhook
    (:func:`slack_events`) and the Socket Mode listener
    (``services.slack.socket_mode``). Callers are responsible for
    authenticating the payload first — the webhook verifies the Slack
    signature, Socket Mode trusts the app-token-authenticated WebSocket. This
    function never raises: a Slack delivery must always be acknowledged.
    """
    try:
        if data.get('type') != 'event_callback':
            return

        event = data.get('event', {})
        event_type = event.get('type')

        # A message in a channel (only delivered when the app subscribes to
        # message.channels): nothing is read here, the channel is just moved
        # to the front of the queue for the chat reader. A person's message in
        # a DM with Aurora (message.im) goes on to be answered like an @mention.
        direct = is_direct_message_to_aurora(event)
        if event_type == 'message' and not direct:
            _note_channel_message(event, data.get('team_id'))
            return

        # Handle app_mention events (when someone @mentions Aurora) and DMs
        if event_type == 'app_mention' or direct:
            # Extract event details first
            channel = event.get('channel')
            ts = event.get('ts')  # Current message timestamp
            thread_ts = event.get('thread_ts') or event.get('ts')  # Parent thread timestamp
            slack_user_id = event.get('user')  # Slack user ID of person who @mentioned
            text = event.get('text', '')
            team_id = data.get('team_id')
            
            client = None
            response_text = None
            trigger_background = False
            user_id = None  # Aurora user the chat runs as
            asked_by = None  # Slack display name, when users.info returned one
            as_general_viewer = False
            label_user_id = None  # Who connected Slack; channel names live on their rows

            try:
                # 1. Resolve Identity and Client
                # Bots first so a mention loop never calls users.info.
                if event.get('bot_id') or event.get('subtype') == 'bot_message':
                    logger.info("Ignoring @mention from a bot in team %s", sanitize(team_id))
                elif not slack_user_id or not team_id:
                    logger.info("Ignoring @mention with no Slack user or team")
                else:
                    sender = describe_slack_sender(slack_user_id, team_id)
                    workspace_user_id = sender["workspace_user_id"]
                    label_user_id = workspace_user_id
                    # Replies use the workspace bot token. The chat still runs as the sender.
                    if workspace_user_id:
                        client = get_slack_client_for_user(workspace_user_id)
                    if not client:
                        logger.error("Failed to create Slack client for workspace %s", sanitize(team_id))
                    else:
                        user_id, as_general_viewer, refusal = admit_slack_sender(sender)
                        if refusal:
                            logger.info(
                                "Refusing Slack user %s in workspace %s",
                                sanitize(slack_user_id), sanitize(team_id),
                            )
                            response_text = refusal
                        else:
                            member = sender["member"] or {}
                            asked_by = member.get("display_name")
                            # Guest questions are checked as a general viewer, not the connector owner.
                            if as_general_viewer:
                                logger.info(
                                    "Slack user %s has no Aurora account; answering as a general viewer",
                                    sanitize(slack_user_id),
                                )
                            else:
                                logger.info(
                                    "Slack user %s resolved to Aurora user %s",
                                    sanitize(slack_user_id), sanitize(user_id),
                                )
                
                # 2. Logic processing (if no errors yet and client exists)
                if client and not response_text:
                    # Drop Aurora's mention only. Other <@USERID> tokens are who to tag.
                    bot_user_ids = mention_bot_ids(data.get("authorizations"))
                    # Some deliveries omit authorizations; the install stored our bot id.
                    if not bot_user_ids:
                        stored_bot = (get_user_token_data(user_id, "slack") or {}).get("bot_user_id")
                        bot_user_ids = mention_bot_ids(None, stored_bot)
                    clean_msg = strip_bot_mentions(text, bot_user_ids)

                    # Bare @Aurora with no question — send the intro, don't start a chat.
                    if not clean_msg:
                        response_text = _intro_text(direct)
                    elif is_demo_request(clean_msg):
                        # Canned sample incident, played in this thread. No chat, no data access.
                        run_demo_incident_task.delay(team_id, channel, thread_ts)
                    else:
                        from utils.auth.stateless_auth import get_org_id_for_user
                        from utils.auth.viewer_run import viewer_may_run

                        org_id = get_org_id_for_user(user_id)
                        # Guests were already allowed by the manage-page toggle.
                        # An Aurora viewer still follows the Access tab switch.
                        if not as_general_viewer and org_id and not viewer_may_run(user_id, org_id):
                            response_text = "Starting a chat isn't enabled for your role. Ask an admin to turn it on."
                        else:
                            response_text = "Thinking..."
                            trigger_background = True
                            # <@USERID> is the only form Slack will notify on.
                            text = format_asked_by(slack_user_id, asked_by, clean_msg)

                # 3. Execution
                if client:
                    if response_text:
                        try:
                            if trigger_background:
                                # Determine session logic early to know if we need channel context
                                msg_thread_ts = event.get('thread_ts')
                                
                                incident_id = None
                                session_id = None
                                context_messages = []
                                channel_context = None
                                final_thread_ts = None
                                
                                if msg_thread_ts and msg_thread_ts != ts:
                                    # Reply in thread — send "Thinking..." then fetch thread context
                                    sent_msg = client.send_message(
                                        channel=channel, 
                                        text=response_text, 
                                        thread_ts=thread_ts
                                    )
                                    session_id, incident_id = get_session_from_thread(
                                        user_id, channel, msg_thread_ts,
                                        access_as="general_viewer" if as_general_viewer else None,
                                        client=client,
                                    )
                                    context_messages = get_thread_messages(client, channel, msg_thread_ts)
                                    final_thread_ts = msg_thread_ts
                                else:
                                    # People type a DM follow-up at the top level, not in
                                    # the thread: carry on the chat it follows.
                                    if direct:
                                        session_id = get_latest_dm_session(
                                            user_id, channel, DM_FOLLOW_UP_WINDOW_MINUTES,
                                        )
                                    elif not as_general_viewer:
                                        # In an incident's own channel people ask at the top
                                        # level too: a follow-up on that incident all the same.
                                        incident_id, session_id = get_incident_by_slack_message(
                                            user_id, None, channel, client,
                                        )
                                    final_thread_ts = ts
                                if direct and final_thread_ts == ts and session_id:
                                    # The DM's chat already holds the conversation; no channel
                                    # read. An incident's RCA session does not hold its channel's.
                                    sent_msg = client.send_message(
                                        channel=channel, text=response_text, thread_ts=thread_ts,
                                    )
                                elif final_thread_ts == ts:
                                    # New top-level message — parallelize "Thinking..." send with channel context fetch
                                    from concurrent.futures import ThreadPoolExecutor
                                    with ThreadPoolExecutor(max_workers=2) as pool:
                                        thinking_future = pool.submit(
                                            client.send_message,
                                            channel=channel,
                                            text=response_text,
                                            thread_ts=thread_ts
                                        )
                                        context_future = pool.submit(
                                            get_channel_context_with_threads, client, channel, 5
                                        )
                                        sent_msg = thinking_future.result()
                                        channel_context = context_future.result()
                            else:
                                # Non-background response (e.g. auth error) — just send normally
                                client.send_message(
                                    channel=channel, 
                                    text=response_text, 
                                    thread_ts=thread_ts
                                )
                            
                            if trigger_background and sent_msg:
                                thinking_ts = sent_msg.get('ts')
                                # Keep every thread this DM chat answered in findable.
                                dm_threads = None
                                if direct:
                                    dm_threads = [final_thread_ts]  # seeds a new chat
                                    if session_id:
                                        link_dm_thread(user_id, session_id, final_thread_ts)
                                
                                logger.info(
                                    "Processing %s in channel %s, thread %s",
                                    "Slack DM" if direct else "@Aurora mention",
                                    sanitize(channel), sanitize(final_thread_ts),
                                )
                                
                                send_message_to_aurora(
                                    user_id=user_id,
                                    message_text=text,
                                    channel=channel,
                                    thread_ts=final_thread_ts,
                                    incident_id=incident_id,
                                    session_id=session_id,
                                    context_messages=context_messages,
                                    channel_context=channel_context,
                                    thinking_message_ts=thinking_ts,
                                    label_user_id=label_user_id,
                                    access_as="general_viewer" if as_general_viewer else None,
                                    slack_sender=(slack_user_id, team_id),
                                    dm_threads=dm_threads,
                                )
                        except Exception as e:
                            logger.error(f"Failed to send message to Slack: {e}")
                            # Try to inform user if main message failed
                            try:
                                client.send_message(
                                    channel=channel, 
                                    text="Sorry, something went wrong while processing your request.", 
                                    thread_ts=thread_ts
                                )
                            # Best-effort fallback notice; nothing left to do if even this fails.
                            except Exception:
                                logger.warning("Failed to send fallback error message to Slack", exc_info=True)

            except Exception as e:
                logger.error(f"Error processing app_mention: {e}", exc_info=True)
                # Try to send error message if client available and we haven't sent a response yet
                if client and not response_text:
                     try:
                         client.send_message(
                             channel=channel, 
                             text="Sorry, something went wrong processing your request.", 
                             thread_ts=thread_ts
                         )
                     # Best-effort fallback notice; nothing left to do if even this fails.
                     except Exception:
                         logger.warning("Failed to send fallback error message to Slack", exc_info=True)
            
                return

        # Someone opened Aurora's Home tab: render the setup checklist.
        if event_type == 'app_home_opened':
            if event.get('tab') == 'home' and event.get('user') and data.get('team_id'):
                publish_home_task.delay(data['team_id'], event['user'])
            return

        # Aurora was added to a channel (e.g. an incident.io-created one) —
        # auto-register + describe it so it becomes a routing target.
        if event_type == 'member_joined_channel':
            _handle_member_joined(event, data.get('team_id'))
            return

        # Nothing to do for other event types.
        return

    except Exception as e:
        logger.error(f"Error handling Slack event: {e}", exc_info=True)
        return  # Swallow: a Slack delivery must always be acknowledged.


@slack_events_bp.route("/events", methods=["POST"])
def slack_events():
    """
    Slack Events API webhook endpoint.
    Handles @Aurora mentions and routes them to the chat system.

    Thin transport wrapper: verifies the Slack signature, answers the
    url_verification challenge, then hands the payload to
    :func:`process_event_callback`. Socket Mode reuses that same core without
    going through this route.
    """
    try:
        # Get raw request body for signature verification
        raw_body = request.get_data()
        timestamp = request.headers.get('X-Slack-Request-Timestamp', '')
        signature = request.headers.get('X-Slack-Signature', '')

        # Verify request came from Slack
        if not verify_slack_signature(raw_body, timestamp, signature):
            logger.warning("Invalid Slack signature")
            return jsonify({"error": "Invalid signature"}), 403

        # Parse JSON payload
        data = request.get_json()

        # Handle Slack URL verification challenge
        if data.get('type') == 'url_verification':
            return jsonify({"challenge": data.get('challenge')})

        # Shared core (also used by Socket Mode)
        process_event_callback(data)
        return jsonify({"ok": True}), 200

    except Exception as e:
        logger.error(f"Error handling Slack event: {e}", exc_info=True)
        return jsonify({"ok": True}), 200  # Always acknowledge to Slack


def process_interaction(payload: dict) -> dict:
    """Dispatch a Slack interactivity ``payload`` to the right handler.

    Transport-agnostic core shared by the HTTP interactivity webhook
    (:func:`slack_interactions`) and the Socket Mode listener. Returns the
    response body Slack expects as a plain dict (the webhook ``jsonify``s it;
    Socket Mode acks the envelope and, when a non-empty body is returned,
    posts it back over the socket). Callers authenticate the payload first.
    Never raises.
    """
    try:
        # Extract key information
        interaction_type = payload.get('type')
        team_id = payload['team']['id']
        slack_user_id = payload['user']['id']
        channel_id = payload.get('channel', {}).get('id')

        logger.info(f"Received Slack interaction: type={sanitize(interaction_type)}, user={sanitize(slack_user_id)}, team={sanitize(team_id)}")

        # Handle button actions
        if interaction_type == 'block_actions':
            actions = payload.get('actions', [])
            if not actions:
                return {"text": "No action specified"}

            action = actions[0]  # Handle first action
            action_id = action.get('action_id', '')

            # Handle "Run Suggestion" buttons
            if action_id.startswith('run_suggestion_'):
                return _handle_run_suggestion(
                    payload=payload,
                    action=action,
                    slack_user_id=slack_user_id,
                    team_id=team_id,
                    channel_id=channel_id
                )

            # "Continue investigating" on the card of an RCA that stopped early
            if action_id.startswith(CONTINUE_ACTION_PREFIX):
                return _handle_continue_investigation(
                    payload=payload,
                    action=action,
                    slack_user_id=slack_user_id,
                    team_id=team_id,
                    channel_id=channel_id,
                )

            # Handle "More details" button
            if action_id.startswith('suggestion_details_'):
                return _handle_suggestion_details(
                    payload=payload,
                    action=action,
                    slack_user_id=slack_user_id,
                    team_id=team_id,
                    channel_id=channel_id
                )

            # The buttons on a reply Aurora posted without being asked
            if action_id.startswith(_AURORA_SPEAK_PREFIX):
                return _handle_aurora_speak(
                    payload=payload,
                    action=action,
                    slack_user_id=slack_user_id,
                    team_id=team_id,
                    channel_id=channel_id
                )

            # "Not a problem" / "Stop this check" on a worth-a-look post
            if action_id in _DETECTION_NUDGE_ACTIONS:
                return _handle_detection_nudge(
                    payload=payload,
                    action=action,
                    slack_user_id=slack_user_id,
                    team_id=team_id,
                    channel_id=channel_id
                )

            # "Delete" / "Keep" on the question about a service that is gone
            if action_id in _AUTO_MONITOR_ACTIONS:
                return _handle_auto_monitor_answer(
                    payload=payload,
                    action=action,
                    slack_user_id=slack_user_id,
                    team_id=team_id,
                    channel_id=channel_id
                )

            # Handle "Dismiss" on a right-sizing recommendation card
            if action_id.startswith(_HPA_VPA_DISMISS_PREFIX):
                return _handle_hpa_vpa_dismiss(
                    payload=payload,
                    action=action,
                    slack_user_id=slack_user_id,
                    team_id=team_id,
                    channel_id=channel_id
                )

            # "See a demo incident" from the welcome DM or the App Home. The
            # Home tab has no channel, so the demo goes to the clicker's DM.
            if action_id == DEMO_ACTION_ID:
                run_demo_incident_task.delay(team_id, channel_id or slack_user_id, None)
                return {"text": ""}

            # Onboarding url buttons open the app; nothing to do server-side.
            if action_id.startswith(LINK_ACTION_PREFIX):
                return {"text": ""}

            # "View PR" is a url button: ack with an empty body so Slack does not
            # replace the card with the default "Interaction received" text.
            if action_id.startswith(_HPA_VPA_VIEW_PR_PREFIX):
                return {"text": ""}

        # Default response for unhandled interactions
        return {"text": "Interaction received"}

    except Exception as e:
        logger.error(f"Error handling Slack interaction: {e}", exc_info=True)
        return {"text": "Sorry, something went wrong processing your action."}


@slack_events_bp.route("/interactions", methods=["POST"])
def slack_interactions():
    """
    Slack Interactive Components webhook endpoint.
    Handles button clicks, dropdowns, and other interactive elements.

    Thin transport wrapper: verifies the Slack signature and parses the
    form-encoded payload, then hands off to :func:`process_interaction`.
    """
    try:
        # Get raw request body for signature verification
        raw_body = request.get_data()
        timestamp = request.headers.get('X-Slack-Request-Timestamp', '')
        signature = request.headers.get('X-Slack-Signature', '')

        # Verify request came from Slack
        if not verify_slack_signature(raw_body, timestamp, signature):
            logger.warning("Invalid Slack signature on interaction")
            return jsonify({"error": "Invalid signature"}), 403

        # Parse payload (comes as form-encoded)
        payload_str = request.form.get('payload')
        if not payload_str:
            logger.error("No payload in interaction request")
            return jsonify({"error": "No payload"}), 400

        payload = json.loads(payload_str)

        # Shared core (also used by Socket Mode)
        return jsonify(process_interaction(payload)), 200

    except Exception as e:
        logger.error(f"Error handling Slack interaction: {e}", exc_info=True)
        return jsonify({"text": "Sorry, something went wrong processing your action."}), 200




def _handle_run_suggestion(payload: dict, action: dict, slack_user_id: str, team_id: str, channel_id: str) -> dict:
    """
    Handle the "Run Suggestion" button click.
    
    Security checks:
    1. Authenticate the clicker (map Slack user to Aurora user)
    2. Verify the clicker owns the incident/session
    3. Execute command with the clicker's credentials
    """
    try:
        # 1. AUTHENTICATE: Who clicked the button?
        clicker_user_id = aurora_user_for_slack_sender(slack_user_id, team_id)
        
        if not clicker_user_id:
            logger.warning(f"Unauthenticated Slack user {sanitize(slack_user_id)} (team {sanitize(team_id)}) tried to run suggestion")
            
            # Try to send ephemeral message using workspace credentials
            workspace_user_id = get_user_id_from_slack_team(team_id)
            if workspace_user_id:
                try:
                    workspace_token_data = get_user_token_data(workspace_user_id, "slack")
                    if workspace_token_data:
                        workspace_client = SlackClient(workspace_token_data.get('access_token'))
                        workspace_client._make_request(
                            "POST",
                            "chat.postEphemeral",
                            {
                                "channel": channel_id,
                                "user": slack_user_id,
                                "text": f"WARNING: You're not authenticated in Aurora.\n\nTo run commands in this Slack workspace, connect your Aurora account:\n{FRONTEND_URL}/settings/integrations\n\nClick 'Connect' for Slack and authorize this workspace."
                            }
                        )
                        logger.info(f"Sent unauthenticated warning to Slack user {sanitize(slack_user_id)}")
                except Exception as e:
                    logger.error(f"Failed to send unauthenticated warning to Slack user {sanitize(slack_user_id)}: {e}", exc_info=True)
            
            return {"text": ""}
        
        # 2. PARSE ACTION: Extract incident_id and suggestion_id
        value = action.get('value', '')  # Format: "incident_id:suggestion_id"
        if ':' not in value:
            logger.error(f"Invalid action value format: {sanitize(value)}")
            return {"text": "Invalid action format"}
        
        incident_id, suggestion_id = value.split(':', 1)
        
        # 3. FETCH SUGGESTION from database
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, clicker_user_id, log_prefix="[SlackEvents:run_suggestion]")
                cursor.execute(
                    """
                    SELECT s.command, s.title, s.risk, i.user_id, i.org_id, i.aurora_chat_session_id, u.email
                    FROM incident_suggestions s
                    JOIN incidents i ON s.incident_id = i.id
                    LEFT JOIN users u ON i.user_id = u.id
                    WHERE s.id = %s AND s.incident_id = %s
                    """,
                    (suggestion_id, incident_id)
                )
                row = cursor.fetchone()
                
                if not row:
                    logger.error(f"Suggestion {suggestion_id} not found for incident {incident_id}")
                    return {"text": "WARNING: Suggestion not found"}
                
                command, title, risk, _incident_owner_id, incident_org_id, chat_session_id, _owner_email = row

                # Fetch the clicker's org_id
                cursor.execute("SELECT org_id FROM users WHERE id = %s", (clicker_user_id,))
                clicker_row = cursor.fetchone()
                clicker_org_id = clicker_row[0] if clicker_row else None
        
        # 4. AUTHORIZE: Only members of the same org can run commands
        if clicker_org_id is None or clicker_org_id != incident_org_id:
            logger.warning(f"User {clicker_user_id} (org {clicker_org_id}) tried to run suggestion for incident in org {incident_org_id}")
            client = get_slack_client_for_user(clicker_user_id)
            if client:
                try:
                    client._make_request(
                        "POST",
                        "chat.postEphemeral",
                        {
                            "channel": channel_id,
                            "user": slack_user_id,
                            "text": "WARNING: Unauthorized\n\nYou don't have access to this incident. Only members of the same organization can run suggested commands."
                        }
                    )
                except Exception as e:
                    logger.error(f"Failed to send unauthorized message to Slack user {sanitize(slack_user_id)}: {e}", exc_info=True)
            
            return {"text": ""}

        # A viewer with chat turned off must not start a background run.
        from utils.auth.viewer_run import viewer_may_run
        try:
            may_run = viewer_may_run(clicker_user_id, clicker_org_id)
        except Exception:
            logger.exception("Viewer chat check failed for a Slack suggestion")
            may_run = False
        if not may_run:
            # The clicker may have no personal Slack token. The workspace client
            # can still tell them why the button did nothing.
            _send_ephemeral(
                _slack_client_for_feedback(clicker_user_id, team_id),
                channel_id,
                slack_user_id,
                "Starting a chat isn't enabled for your role. Ask an admin to turn it on.",
            )
            return {"text": ""}
        
        # 5. EXECUTE: Run the command with the clicker's credentials
        logger.info(f"User {clicker_user_id} executing suggestion: {title} ({risk} risk)")
        
        # Get Slack client for clicker to post updates
        client = get_slack_client_for_user(clicker_user_id)
        
        # Get thread_ts from the message (to reply in thread)
        message_ts = payload.get('message', {}).get('ts')
        
        # Get clicker's display name from Slack
        clicker_name = payload.get('user', {}).get('name', 'user')
        
        # Send immediate acknowledgment in thread
        thinking_message_ts = None
        if client and message_ts:
            try:
                result = client.send_message(
                    channel=channel_id,
                    text=f"Executing: *{title}*\n`{command[:200]}{'...' if len(command) > 200 else ''}`\n\n_Running with {clicker_name}'s credentials..._",
                    thread_ts=message_ts
                )
                if result:
                    thinking_message_ts = result.get('ts')
            except Exception as e:
                logger.error(f"Failed to send acknowledgment message: {e}")
        
        # Trigger background chat task to execute the command
        # Use agent mode for execution (not read-only)
        if chat_session_id:
            question = f"Execute this command: {command}"
            
            run_background_chat.delay(
                user_id=clicker_user_id,
                session_id=chat_session_id,
                initial_message=question,
                trigger_metadata={
                    "source": "slack_button",
                    "channel": channel_id,
                    "thread_ts": message_ts,
                    "thinking_message_ts": thinking_message_ts,  # Message to update with results
                    "suggestion_id": suggestion_id,
                    "incident_id": incident_id,
                },
                provider_preference=None,  # Use default providers
                incident_id=incident_id,
                send_notifications=False,
                mode="agent"  # AGENT MODE for execution
            )
            
            logger.info(f"Triggered execution of suggestion {suggestion_id} for user {clicker_user_id}")
            
            # Return success response (updates the button UI)
            return {
                "text": f"Executing: {title}\n\nResults will appear in the thread shortly."
            }
        else:
            logger.error(f"No chat session found for incident {incident_id}")
            return {"text": "WARNING: No chat session found for this incident"}
    
    except Exception as e:
        logger.error(f"Error handling run_suggestion action: {e}", exc_info=True)
        return {"text": "WARNING: Failed to execute command. Please try again."}


def _handle_continue_investigation(payload: dict, action: dict, slack_user_id: str, team_id: str, channel_id: str) -> dict:
    """Continue an RCA that stopped early, for a clicker who may write incidents.

    Always acks with an empty body. On success the card's button becomes a
    "continuing" note and a notice goes in the thread; the finished report
    replaces the card and the notice says how it ended. A refusal goes to the
    clicker (ephemeral) and leaves the card as it is.
    """
    from chat.background.continuation import ContinueRefused, continue_investigation
    from utils.auth.enforcer import enforce_with_reload
    from utils.auth.stateless_auth import get_org_id_for_user

    from utils.validation import is_valid_uuid

    incident_id = action.get('value') or action.get('action_id', '')[len(CONTINUE_ACTION_PREFIX):]
    if not is_valid_uuid(incident_id):
        logger.warning("Ignoring a Continue click with an invalid incident id")
        return {"text": ""}
    clicker_user_id = aurora_user_for_slack_sender(slack_user_id, team_id)
    feedback = _slack_client_for_feedback(clicker_user_id, team_id) if clicker_user_id else None
    if not clicker_user_id:
        workspace_user_id = get_user_id_from_slack_team(team_id)
        client = get_slack_client_for_user(workspace_user_id) if workspace_user_id else None
        _send_ephemeral(
            client, channel_id, slack_user_id,
            f"Connect your Aurora account to continue investigations: {FRONTEND_URL}/settings/integrations",
        )
        return {"text": ""}
    try:
        org_id = get_org_id_for_user(clicker_user_id)
        if not org_id or not enforce_with_reload(clicker_user_id, org_id, "incidents", "write"):
            _send_ephemeral(feedback, channel_id, slack_user_id,
                            "Your role can't continue investigations. Ask an admin for access.")
            return {"text": ""}
    except Exception:
        logger.exception("Failed to check who may continue investigation %s from Slack", sanitize(incident_id))
        _send_ephemeral(feedback, channel_id, slack_user_id,
                        "Something went wrong continuing the investigation. Please try again.")
        return {"text": ""}

    import uuid

    from utils.notifications.slack_notification_service import reserve_continue_notice

    # The card and its thread show the continuation before it is queued, so
    # nothing the run does when it ends can be overwritten by them. A click
    # first reserves the incident's notice record: a second click on the same
    # card (a double click, another user, a redelivery) finds it held and
    # leaves the active continuation's card and notice alone.
    message = payload.get('message') or {}
    clicker_name = (payload.get('user') or {}).get('name', 'someone')
    token = uuid.uuid4().hex
    reserved = reserve_continue_notice(incident_id, token)
    marked = _mark_continuing(feedback, channel_id, message, incident_id, clicker_name, token) if reserved else {}
    try:
        continue_investigation(incident_id, clicker_user_id, org_id)
    except ContinueRefused as refused:
        if reserved:
            _unmark_continuing(feedback, channel_id, message, incident_id, marked, token)
        _send_ephemeral(feedback, channel_id, slack_user_id, f"Can't continue: {refused}.")
        return {"text": ""}
    except Exception:
        logger.exception("Failed to continue investigation %s from Slack", sanitize(incident_id))
        if reserved:
            _unmark_continuing(feedback, channel_id, message, incident_id, marked, token)
        _send_ephemeral(feedback, channel_id, slack_user_id,
                        "Something went wrong continuing the investigation. Please try again.")
        return {"text": ""}
    if not reserved:
        # The record was held, yet this click's continuation was accepted: the
        # record belonged to a run that already ended. This run takes it over.
        _mark_continuing(feedback, channel_id, message, incident_id, clicker_name, token)
    return {"text": ""}


def _mark_continuing(
    feedback, channel_id: str, message: dict, incident_id: str, clicker_name: str, token: str,
) -> dict:
    """Swap the card's button for a "continuing" note and post the thread notice.

    Returns what was changed, for _unmark_continuing to undo. With no notice
    posted, the click's reservation (*token*) is released: there is nothing
    for the run to update when it ends.
    """
    from utils.notifications.slack_notification_service import (
        continuing_blocks, forget_continue_notice, remember_continue_notice,
    )

    marked: dict = {}
    message_ts = message.get('ts')
    if not (feedback and message_ts):
        forget_continue_notice(incident_id, token)
        return marked
    if message.get('blocks'):
        try:
            feedback.update_message(
                channel_id, message_ts, message.get('text') or "Investigation",
                blocks=continuing_blocks(message['blocks'], clicker_name),
            )
            marked['card'] = True
        except Exception:
            logger.warning("Could not mark the card of incident %s as continuing", sanitize(incident_id))
    try:
        notice = feedback.send_message(
            channel=channel_id,
            text=f"Continuing the investigation (requested by {clicker_name}). "
                 "The report above will update when it finishes.",
            thread_ts=message_ts,
        )
        notice_ts = notice.get('ts') if isinstance(notice, dict) else None
        if notice_ts:
            marked['notice_ts'] = notice_ts
            # Updated with the outcome when the continuation ends.
            remember_continue_notice(incident_id, channel_id, notice_ts, clicker_name,
                                     card_ts=message_ts, card_blocks=message.get('blocks'), token=token)
    except Exception:
        logger.warning("Could not post the continuation notice for incident %s", sanitize(incident_id))
    if 'notice_ts' not in marked:
        forget_continue_notice(incident_id, token)
    return marked


def _unmark_continuing(
    feedback, channel_id: str, message: dict, incident_id: str, marked: dict, token: str,
) -> None:
    """Put the card and thread back as they were: this click's continuation never started.

    Each step stands alone, so a notice Slack would not delete still leaves
    the card its button. The click's reservation is released either way:
    nothing else would ever clean it up, and kept it would hold off the next
    click for hours.
    """
    from utils.notifications.slack_notification_service import forget_continue_notice

    if marked.get('notice_ts'):
        try:
            feedback.delete_message(channel_id, marked['notice_ts'])
        except Exception:
            logger.warning("Could not delete the continuation notice of incident %s", sanitize(incident_id))
    if marked.get('card'):
        try:
            feedback.update_message(channel_id, message['ts'], message.get('text') or "Investigation",
                                    blocks=message['blocks'])
        except Exception:
            logger.warning("Could not restore the card of incident %s", sanitize(incident_id))
    forget_continue_notice(incident_id, token)


def _handle_suggestion_details(payload: dict, action: dict, slack_user_id: str, team_id: str, channel_id: str) -> dict:
    """
    Handle the "More details" button click.
    Shows the suggestion description as an ephemeral message (only visible to clicker).
    
    Authorization: Anyone authenticated to Aurora can view details (no ownership check).
    """
    try:
        # 1. AUTHENTICATE: Who clicked?
        clicker_user_id = aurora_user_for_slack_sender(slack_user_id, team_id)
        
        if not clicker_user_id:
            logger.warning(f"Unauthenticated Slack user {sanitize(slack_user_id)} (team {sanitize(team_id)}) tried to view suggestion details")
            
            # Send ephemeral message using workspace credentials
            workspace_user_id = get_user_id_from_slack_team(team_id)
            if workspace_user_id:
                try:
                    workspace_token_data = get_user_token_data(workspace_user_id, "slack")
                    if workspace_token_data:
                        workspace_client = SlackClient(workspace_token_data.get('access_token'))
                        workspace_client._make_request(
                            "POST",
                            "chat.postEphemeral",
                            {
                                "channel": channel_id,
                                "user": slack_user_id,
                                "text": f"WARNING: You're not authenticated in Aurora.\n\nTo view details and run commands in this Slack workspace, connect your Aurora account:\n{FRONTEND_URL}/settings/integrations\n\nClick 'Connect' for Slack and authorize this workspace."
                            }
                        )
                except Exception as e:
                    logger.error(f"Failed to send unauthenticated warning to Slack user {sanitize(slack_user_id)}: {e}", exc_info=True)

            return {"text": ""}

        # 2. NO OWNERSHIP CHECK - anyone authenticated can view details
        
        # 3. PARSE VALUE: Extract incident_id and suggestion_id
        value = action.get('value', '')
        
        if ':details' not in value:
            logger.error(f"Invalid details value format: {sanitize(value)}")
            return {"text": ""}
        
        # Format: "incident_id:suggestion_id:details"
        parts = value.rsplit(':details', 1)[0]
        if ':' not in parts:
            return {"text": ""}
        
        incident_id, suggestion_id = parts.split(':', 1)
        
        # 4. FETCH SUGGESTION DETAILS from database
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                # No RLS needed — incident_suggestions not RLS-protected
                cursor.execute(
                    """
                    SELECT s.title, s.description, s.command, s.type, s.risk
                    FROM incident_suggestions s
                    WHERE s.id = %s AND s.incident_id = %s
                    """,
                    (suggestion_id, incident_id)
                )
                row = cursor.fetchone()
                
                if not row:
                    logger.error(f"Suggestion {suggestion_id} not found")
                    return {"text": ""}
                
                title, description, command, stype, risk = row
        
        # 5. SEND EPHEMERAL MESSAGE with details (no ownership check - anyone can view)
        client = get_slack_client_for_user(clicker_user_id)
        
        if client:
            try:
                # Build details message
                details_parts = [f"*{title}*"]
                
                if description:
                    details_parts.append(f"\n{description}")
                
                # Truncate extremely long commands (Slack ephemeral limit is ~40k chars)
                max_command_length = 10000
                if len(command) > max_command_length:
                    command_display = command[:max_command_length] + f"\n... [command truncated from {len(command)} to {max_command_length} characters]"
                else:
                    command_display = command
                
                details_parts.append(f"\n*Full Command:*\n```{command_display}```")
                details_parts.append(f"\n*Type:* {stype}")
                details_parts.append(f"*Risk Level:* {risk}")
                
                details_text = "\n".join(details_parts)
                
                # Send ephemeral message (only visible to clicker)
                client._make_request(
                    "POST",
                    "chat.postEphemeral",
                    {
                        "channel": channel_id,
                        "user": slack_user_id,
                        "text": details_text
                    }
                )
                
            except Exception as e:
                logger.error(f"Failed to send ephemeral details message to Slack user {sanitize(slack_user_id)}: {e}", exc_info=True)
        
        # Return empty response (interaction already handled)
        return {"text": ""}
    
    except Exception as e:
        logger.error(f"Error handling suggestion_details action: {e}", exc_info=True)
        return {"text": ""}


def _send_ephemeral(client, channel_id: str, slack_user_id: str, text: str) -> None:
    """Best-effort ephemeral reply. Never raises into an interaction response."""
    if not client:
        # Callers must not have to guard this: silence is how a click ends up
        # indistinguishable from a broken button.
        logger.warning(
            "No Slack client available to tell user %s: %s",
            sanitize(slack_user_id), text[:120],
        )
        return
    try:
        client._make_request(
            "POST",
            "chat.postEphemeral",
            {"channel": channel_id, "user": slack_user_id, "text": text},
        )
    except Exception:
        logger.exception(
            "Failed to send ephemeral message to Slack user %s", sanitize(slack_user_id)
        )


def _slack_client_for_feedback(clicker_user_id: str, team_id: str):
    """A client that can post feedback about a click, with a workspace fallback.

    The clicker may have no Slack credential of their own even though they are a
    real Aurora user in the right org. Their *action* still succeeds, so the
    acknowledgement has to fall back to the workspace token rather than vanish --
    otherwise the DB transition and PR close both happen while the card keeps its
    live Dismiss button and no message ever appears.
    """
    client = get_slack_client_for_user(clicker_user_id)
    if client:
        return client
    try:
        workspace_user_id = get_user_id_from_slack_team(team_id)
        if workspace_user_id:
            token_data = get_user_token_data(workspace_user_id, "slack")
            if token_data and token_data.get("access_token"):
                logger.info("Using workspace Slack token for interaction feedback")
                return SlackClient(token_data["access_token"])
    except Exception:
        logger.exception("Could not build a workspace Slack client for interaction feedback")
    return None


def _warn_unauthenticated_clicker(slack_user_id: str, team_id: str, channel_id: str) -> None:
    """Nudge a Slack user who has no Aurora account to connect one."""
    logger.warning(
        "Unauthenticated Slack user %s (team %s) tried to dismiss a recommendation",
        sanitize(slack_user_id), sanitize(team_id),
    )
    try:
        workspace_user_id = get_user_id_from_slack_team(team_id)
        if not workspace_user_id:
            return
        workspace_token_data = get_user_token_data(workspace_user_id, "slack")
        # An access_token-less record would build a client that sends
        # "Bearer None" and fails every call, so treat it as no client at all.
        if workspace_token_data and workspace_token_data.get('access_token'):
            _send_ephemeral(
                SlackClient(workspace_token_data['access_token']),
                channel_id, slack_user_id,
                f"WARNING: You're not authenticated in Aurora.\n\nTo dismiss recommendations, "
                f"connect your Aurora account:\n{FRONTEND_URL}/settings/integrations\n\n"
                f"Click 'Connect' for Slack and authorize this workspace.",
            )
    except Exception:
        logger.exception("Failed to warn unauthenticated Slack user %s", sanitize(slack_user_id))


# The two answers on a "worth a look" post (services/detection/attention.py).
_DETECTION_NUDGE_ACTIONS = ("detection_nudge_false", "detection_nudge_stop")
_DETECTION_NUDGE_REPLIES = {
    "false": "Marked not a problem by <@%s>. I counted it against this check.",
    "stopped": "Check stopped by <@%s>. I will not run it again.",
}
_DETECTION_NUDGE_NOTES = {
    "already": "That was already answered.",
    "not_allowed": "Stopping a check needs the editor role in Aurora.",
    "missing": "I could not find that post's check in your organization.",
}


def _handle_detection_nudge(payload: dict, action: dict, slack_user_id: str, team_id: str, channel_id: str) -> dict:
    """Handle the buttons on a worth-a-look post.

    The answer is applied first and the post is rewritten after, without its
    buttons. Returns an empty body always: a non-empty one would replace the post.
    """
    from services.detection import attention
    from utils.auth.enforcer import enforce_with_reload
    from utils.validation import is_valid_uuid

    try:
        clicker_user_id = aurora_user_for_slack_sender(slack_user_id, team_id)
        if not clicker_user_id:
            _warn_unauthenticated_clicker(slack_user_id, team_id, channel_id)
            return {"text": ""}
        client = _slack_client_for_feedback(clicker_user_id, team_id)
        fire_id = (action.get("value") or "").strip()
        if not is_valid_uuid(fire_id):
            _send_ephemeral(client, channel_id, slack_user_id, _DETECTION_NUDGE_NOTES["missing"])
            return {"text": ""}

        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, clicker_user_id, log_prefix="[SlackEvents:detection_nudge]")
            if not org_id:
                _send_ephemeral(client, channel_id, slack_user_id, _DETECTION_NUDGE_NOTES["missing"])
                return {"text": ""}
            may_stop = enforce_with_reload(clicker_user_id, org_id, "detection_checks", "write")
            done, name = attention.answer(cursor, org_id, fire_id, action.get("action_id", ""), may_stop,
                                        stopped_by=clicker_user_id)
            conn.commit()
        if done == "stopped":
            # A person stopped it, which is a delete: Aurora's memory is told, as from the page.
            from services.detection import deletions

            deletions.note_check(clicker_user_id, name, reason="Stopped from a worth-a-look post in Slack.")

        if done not in _DETECTION_NUDGE_REPLIES:
            _send_ephemeral(client, channel_id, slack_user_id, _DETECTION_NUDGE_NOTES.get(done, "Nothing changed."))
            return {"text": ""}

        # Keep the post, drop the buttons, say who answered.
        message = payload.get("message") or {}
        section = next((b for b in message.get("blocks") or [] if b.get("type") == "section"), None)
        note = _DETECTION_NUDGE_REPLIES[done] % slack_user_id
        blocks = ([section] if section else []) + [
            {"type": "context", "elements": [{"type": "mrkdwn", "text": note}]},
        ]
        if client and message.get("ts"):
            try:
                client.update_message(
                    channel_id, message["ts"], text=(message.get("text") or "") + "\n" + note, blocks=blocks,
                )
            except Exception:
                logger.exception("Failed to rewrite a worth-a-look post after an answer")
        return {"text": ""}
    except Exception:
        logger.exception("Error handling a worth-a-look answer")
        return {"text": ""}


# The two answers to "X seems to be gone. Delete its monitor?" (services/actions/auto_monitors.py).
_AUTO_MONITOR_ACTIONS = ("auto_monitor_delete", "auto_monitor_keep")
_AUTO_MONITOR_REPLIES = {"deleted": "<@%s> deleted its monitor.", "kept": "<@%s> kept its monitor."}
# What replaces the buttons when the question no longer stands.
_AUTO_MONITOR_VOID = {
    "back": "Aurora found it again since this was asked, so its monitor stays.",
    "missing": "Its monitor was already deleted.",
}
_AUTO_MONITOR_NOTES = {
    "already": "Someone already answered that.",
    "not_allowed": "Answering this needs the editor role in Aurora. Ask an editor.",
    "missing": "That monitor no longer exists. Nothing to do.",
    "asked_again": "Nothing changed. This question is out of date: the service came back and went again since, and "
                   "Aurora asks about it anew.",
}


def _close_auto_monitor_question(client, payload: dict, channel_id: str, note: str) -> None:
    """Rewrite the question without its buttons, with what came of it underneath."""
    message = payload.get("message") or {}
    section = next((b for b in message.get("blocks") or [] if b.get("type") == "section"), None)
    blocks = ([section] if section else []) + [{"type": "context", "elements": [{"type": "mrkdwn", "text": note}]}]
    if client and message.get("ts"):
        try:
            client.update_message(channel_id, message["ts"], text=(message.get("text") or "") + "\n" + note, blocks=blocks)
        except Exception:
            logger.exception("Failed to rewrite the question about a service that is gone")


def _handle_auto_monitor_answer(payload: dict, action: dict, slack_user_id: str, team_id: str, channel_id: str) -> dict:
    """Apply the answer, then rewrite the question without its buttons.

    Returns an empty body always: a non-empty one would replace the post.
    """
    from services.actions import auto_monitors
    from utils.auth.enforcer import enforce_with_reload
    from utils.auth.stateless_auth import get_org_id_for_user
    from utils.validation import is_valid_uuid

    client = None
    try:
        clicker_user_id = aurora_user_for_slack_sender(slack_user_id, team_id)
        if not clicker_user_id:
            _warn_unauthenticated_clicker(slack_user_id, team_id, channel_id)
            return {"text": ""}
        client = _slack_client_for_feedback(clicker_user_id, team_id)
        # The row, and which asking of the question the button belongs to (auto_monitors.gone_blocks).
        row_id, _, asked = (action.get("value") or "").strip().partition(":")
        org_id = get_org_id_for_user(clicker_user_id)
        if not is_valid_uuid(row_id) or not org_id:
            _send_ephemeral(client, channel_id, slack_user_id, _AUTO_MONITOR_NOTES["missing"])
            return {"text": ""}
        delete = action.get("action_id") == auto_monitors.ACTION_DELETE
        # Either answer ends the question for everyone, so both need the role a delete needs anywhere.
        may_answer = enforce_with_reload(clicker_user_id, org_id, "actions", "write")
        done, service = auto_monitors.decide(clicker_user_id, row_id, delete, may_answer, asked)
        # "missing" with a service: the monitor was deleted elsewhere. Without one the row is not this org's.
        void = _AUTO_MONITOR_VOID.get(done) if service else None
        if done not in _AUTO_MONITOR_REPLIES and not void:
            _send_ephemeral(client, channel_id, slack_user_id, _AUTO_MONITOR_NOTES.get(done, "Nothing changed."))
            return {"text": ""}

        note = void or _AUTO_MONITOR_REPLIES[done] % slack_user_id
        if done == "deleted":
            note += " If the service comes back, Aurora will watch it again."
        _close_auto_monitor_question(client, payload, channel_id, note)
        return {"text": ""}
    except Exception:
        logger.exception("Error handling the answer about a service that is gone")
        # Nothing changed (the answer is all or nothing), and the buttons are still there to press.
        try:
            _send_ephemeral(client, channel_id, slack_user_id, "That did not work, and nothing was changed. Try again.")
        except Exception:
            logger.exception("Could not say that the answer failed")
        return {"text": ""}


# Every button on a reply Aurora posted unasked (services/detection/chat_voice.py).
_AURORA_SPEAK_PREFIX = "aurora_speak_"


def _speak_action(cursor, conn, workspace: tuple, channel_id: str, action_id: str):
    """Move the channel one step, in Aurora's Slack memory. Returns (level now, louder) or
    (None, louder) when there is no further step or the channel is not one Aurora is in."""
    from services.detection import chat_memory, chat_signals, chat_voice

    workspace_user_id, org_id, team_id = workspace
    louder = action_id == chat_voice.ACTION_LOUDER
    slider = chat_signals.company_level(org_id)
    chat_memory.sync(cursor, org_id)
    channel = chat_signals.channel_level(cursor, org_id, team_id, channel_id, slider)
    level = chat_voice.stepped(channel["level"], louder) if channel else None
    # With the slider at off nothing is read, whatever a channel's line says.
    if level is None or slider == chat_signals.LEVEL_OFF:
        return None, louder
    if not chat_memory.set_channel(cursor, org_id, workspace_user_id, channel_id, level):
        return None, louder
    conn.commit()
    return level, louder


def _speak_clicker(slack_user_id: str, team_id: str, channel_id: str):
    """(client, the org's Slack user, org_id) for someone allowed to answer, else (None, None, None).

    Anyone who is a full member of the workspace may answer, with or without
    an Aurora account: the channel is theirs, and turning Aurora down in it
    should not need a login. Guests and people from other workspaces may not.
    """
    sender = describe_slack_sender(slack_user_id, team_id)
    workspace_user_id, org_id = sender["workspace_user_id"], sender["org_id"]
    client = get_slack_client_for_user(workspace_user_id) if workspace_user_id else None
    if not client or not org_id:
        return None, None, None
    # Membership is the whole test. Having an Aurora account or a Slack token does not make a
    # guest a member of the workspace.
    if not sender["member"]:
        _send_ephemeral(client, channel_id, slack_user_id,
                        "Only members of this workspace can change what Aurora does here.")
        return None, None, None
    return client, workspace_user_id, org_id


def _speak_answer(client, payload: dict, channel_id: str, slack_user_id: str, level, louder: bool) -> None:
    """Tell the channel what changed, in the thread, or the person that nothing did."""
    from services.detection import chat_voice

    if level is None:
        _send_ephemeral(client, channel_id, slack_user_id,
                        "This is as much as I do here." if louder else "I could not change that here.")
        return
    message = payload.get("message") or {}
    client.send_message(
        channel=channel_id, text=chat_voice.level_set_note(level, slack_user_id, louder),
        thread_ts=message.get("thread_ts") or message.get("ts"),
    )


def _handle_aurora_speak(payload: dict, action: dict, slack_user_id: str, team_id: str, channel_id: str) -> dict:
    """Handle "Be quieter here" / "Speak up more here" on a reply Aurora posted unasked.

    Returns an empty body always: a non-empty one would replace the reply.
    """
    from services.detection import chat_intake_enabled

    try:
        if not chat_intake_enabled() or not channel_id:
            return {"text": ""}
        client, workspace_user_id, org_id = _speak_clicker(slack_user_id, team_id, channel_id)
        if client is None:
            return {"text": ""}
        from services.detection import chat_memory

        chat_memory.ensure_section(workspace_user_id, org_id)
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            if not set_rls_context(cursor, conn, workspace_user_id, org_id=org_id,
                                   log_prefix="[SlackEvents:aurora_speak]"):
                return {"text": ""}
            level, louder = _speak_action(
                cursor, conn, (workspace_user_id, org_id, team_id), channel_id, action.get("action_id", ""),
            )
        _speak_answer(client, payload, channel_id, slack_user_id, level, louder)
    except Exception:
        logger.exception("Error handling a button on one of Aurora's unasked replies")
    return {"text": ""}


def _handle_hpa_vpa_dismiss(payload: dict, action: dict, slack_user_id: str, team_id: str, channel_id: str) -> dict:
    """Handle "Dismiss" on a right-sizing recommendation card.

    Dismissing means: close the PR and do not raise this workload again for
    HPA_VPA_COOLDOWN_DAYS, unless the mis-size materially worsens.

    Ordering is deliberate -- DB transition first, then the PR close. A GitHub
    failure therefore leaves the rec dismissed with the PR still open, which is
    the safer direction: we never nag about a workload a human rejected, and a
    stale open PR is visible and closable by hand. GitHub-first would risk
    closing the PR and then losing the cooldown, i.e. exactly the nagging this
    feature exists to prevent. The failure is surfaced on the card so it is
    never silent.

    Always returns 200: Slack retries non-200 responses, which would turn one
    failure into a retry storm.
    """
    from services.actions.hpa_vpa_recommendations import (
        close_pull_request,
        dismiss_recommendation,
    )
    from utils.validation import is_valid_uuid

    try:
        # 1. AUTHENTICATE: who clicked?
        clicker_user_id = aurora_user_for_slack_sender(slack_user_id, team_id)
        if not clicker_user_id:
            _warn_unauthenticated_clicker(slack_user_id, team_id, channel_id)
            return {"text": ""}

        # Resolve a feedback client up-front, falling back to the workspace
        # token. Every branch below reports something, so this must not be None
        # just because the clicker has no personal Slack credential.
        client = _slack_client_for_feedback(clicker_user_id, team_id)

        # 2. PARSE + VALIDATE the recommendation id before any SQL.
        action_id = action.get('action_id', '') or ''
        rec_id = (action.get('value') or action_id[len(_HPA_VPA_DISMISS_PREFIX):]).strip()
        if not is_valid_uuid(rec_id):
            # Empty body: a non-empty `text` in a block_actions response REPLACES
            # the original message, so returning an error string here would wipe
            # the card instead of reporting a problem with it. The ephemeral is
            # what keeps this distinguishable from a dead button.
            logger.error(f"Invalid recommendation id on dismiss action: {sanitize(rec_id)}")
            _send_ephemeral(client, channel_id, slack_user_id,
                            "Sorry -- this card is malformed and cannot be dismissed. "
                            "Please close the PR on GitHub directly.")
            return {"text": ""}

        # 3. TRANSITION: atomic and idempotent. The status='proposed' predicate
        #    *is* the double-click defence -- a second click matches no rows.
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                clicker_org_id = set_rls_context(
                    cursor, conn, clicker_user_id, log_prefix="[SlackEvents:hpa_vpa_dismiss]"
                )
                if not clicker_org_id:
                    logger.error(f"Could not resolve org for Slack clicker {sanitize(slack_user_id)}")
                    _send_ephemeral(client, channel_id, slack_user_id,
                                    "Sorry -- Aurora could not resolve your organization, so this "
                                    "recommendation was not dismissed. Please try again.")
                    return {"text": ""}

                # 4. AUTHORIZE: RLS already scopes reads to the clicker's org;
                #    this exists to give the right message instead of a
                #    confusing "not found", and as defence in depth.
                cursor.execute(
                    "SELECT org_id, status FROM hpa_vpa_recommendations WHERE id = %s::uuid",
                    (rec_id,),
                )
                row = cursor.fetchone()
                if not row or row[0] != clicker_org_id:
                    logger.warning(
                        f"Slack user {sanitize(slack_user_id)} tried to dismiss recommendation outside their org"
                    )
                    _send_ephemeral(client, channel_id, slack_user_id,
                                    "Unauthorized: that recommendation does not belong to your organization.")
                    return {"text": ""}

                dismissed = dismiss_recommendation(cursor, rec_id, clicker_org_id, slack_user_id)
                # Commit before the GitHub call so a slow API cannot hold the row lock.
                conn.commit()

        if not dismissed:
            logger.info(f"Recommendation {rec_id} was already dismissed; no-op")
            _send_ephemeral(client, channel_id, slack_user_id,
                            "That recommendation was already dismissed.")
            return {"text": ""}

        # 5. CLOSE the PR on whichever VCS hosts it. Close as the account that
        #    opened it -- the clicker is a teammate in the same org who may have
        #    no GitHub credential of their own, which would fail every dismissal
        #    except the opener's own.
        pr_number = dismissed.get("pr_number")
        close_as_user_id = dismissed.get("user_id") or clicker_user_id
        close_result = close_pull_request(
            close_as_user_id,
            dismissed.get("vcs_provider") or "github",
            dismissed.get("repo_full_name") or "",
            pr_number,
            timeout=_GITHUB_CLOSE_TIMEOUT,
            pr_url=dismissed.get("pr_url"),
        ) if pr_number else {"error": "No PR recorded for this recommendation"}

        status_line, keep_pr_link = _dismissal_status_line(
            close_result, rec_id, pr_number, slack_user_id, clicker_user_id, clicker_org_id
        )

        # 6. REWRITE the card. Buttons are dropped so it cannot be re-clicked --
        #    the strongest idempotency guarantee, layered on the conditional
        #    UPDATE. The exception is a card that asks for manual work: dropping
        #    every button there would delete the only link to the PR it is asking
        #    someone to go close, so View PR is kept (a link-out, not an action,
        #    so it is not re-clickable in the sense that matters).
        _rewrite_dismissed_card(client, payload, dismissed, rec_id, channel_id, status_line,
                                keep_pr_link=keep_pr_link)

        return {"text": ""}

    except Exception:
        logger.exception("Error handling hpa_vpa_dismiss action")
        return {"text": ""}


def _clear_cooldown_for_merged_pr(rec_id: str, clicker_user_id: str, clicker_org_id: str) -> bool:
    """Mark a recommendation merged, clearing the cooldown the dismissal started.

    Returns whether it succeeded: the dismissal is already committed, so a
    failure here leaves an anti-nag window running on a change a human
    *accepted*, and the card has to say that rather than the intended outcome.
    """
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                # RLS is FORCED on this table, so without the org context the
                # UPDATE silently matches zero rows and mark_merged reports a
                # false "cooldown still running" instead of the real cause.
                if not set_rls_context(cursor, conn, clicker_user_id,
                                       log_prefix="[SlackEvents:hpa_vpa_dismiss]"):
                    logger.error(
                        "Could not resolve org context to mark recommendation %s merged; "
                        "the cooldown is still running on an accepted change", rec_id
                    )
                    return False
                from services.actions.hpa_vpa_recommendations import mark_merged
                cleared = mark_merged(cursor, rec_id, clicker_org_id)
                conn.commit()
                if not cleared:
                    logger.error(
                        "mark_merged matched no rows for recommendation %s; the cooldown "
                        "is still running on an accepted change", rec_id
                    )
                return cleared
    except Exception:
        logger.exception("Failed to mark recommendation %s merged", rec_id)
        return False


def _dismissal_status_line(close_result: dict, rec_id: str, pr_number, slack_user_id: str,
                           clicker_user_id: str, clicker_org_id: str) -> tuple:
    """Status line for the rewritten card, plus whether to keep the View PR link.

    Returns ``(status_line, keep_pr_link)``. The link is kept whenever the line
    asks a human to go look at the PR themselves -- a message requesting manual
    work must not delete the only link to the thing needing it.
    """
    # Imported here, not at module scope, to match this module's convention of
    # keeping services.actions imports function-local (avoids an import cycle:
    # the lifecycle module's card renderer imports from this package).
    from services.actions.hpa_vpa_recommendations import HPA_VPA_COOLDOWN_DAYS

    if close_result.get("already_merged"):
        # A merge is acceptance, not rejection: it must not start an anti-nag
        # window, or the next genuine drift goes unreported.
        if _clear_cooldown_for_merged_pr(rec_id, clicker_user_id, clicker_org_id):
            return (f"*Status:* PR #{pr_number} was already merged -- the change was accepted. "
                    "No cooldown applied."), False
        return (f"*Status:* PR #{pr_number} was already merged -- the change was accepted. "
                f"Aurora could not clear the dismissal, so this workload stays quiet for "
                f"{HPA_VPA_COOLDOWN_DAYS} days."), False

    if close_result.get("unverified"):
        # 404: already closed, or the credential cannot see the repo. Never claim
        # a close we did not observe.
        return (f"*Status:* Dismissed by <@{slack_user_id}> -- Aurora could not confirm PR "
                f"#{pr_number} is closed (it may already be closed, or Aurora may not have "
                f"access). Please check it on GitHub. Aurora will not raise this workload "
                f"again for {HPA_VPA_COOLDOWN_DAYS} days."), True

    if close_result.get("success"):
        return (f"*Status:* Dismissed by <@{slack_user_id}> -- PR #{pr_number} closed. "
                f"Aurora will not raise this workload again for "
                f"{HPA_VPA_COOLDOWN_DAYS} days."), False

    logger.error(
        f"Failed to close PR #{pr_number} for recommendation {rec_id}: {close_result.get('error')}"
    )
    return (f"*Status:* Dismissed by <@{slack_user_id}> -- PR #{pr_number} could not be closed "
            "automatically; please close it on GitHub."), True


def _rewrite_dismissed_card(client, payload: dict, dismissed: dict, rec_id: str,
                            channel_id: str, status_line: str,
                            keep_pr_link: bool = False) -> None:
    """Replace the card with a dismissed version that cannot be re-dismissed.

    ``keep_pr_link`` retains the View PR link-out for the cases where the status
    line asks a human to close the PR themselves -- stripping every button there
    would remove the only link to the PR the message is about.
    """
    if not client:
        logger.warning(
            "No Slack client available to rewrite dismissed card for recommendation %s; "
            "the card keeps its Dismiss button but a second click is a safe no-op", rec_id
        )
        return
    try:
        from chat.backend.agent.tools.hpa_vpa_card_tool import build_recommendation_blocks

        stored = dismissed.get("recommendation") or {}
        rec = {
            "workload": dismissed.get("workload"),
            "service": dismissed.get("service"),
            "environment": dismissed.get("environment"),
            "autoscaler": dismissed.get("autoscaler"),
            "pr_number": dismissed.get("pr_number"),
            "pr_url": dismissed.get("pr_url"),
        }
        for dimension, spec in stored.items():
            if isinstance(spec, dict):
                rec[f"{dimension}_current"] = spec.get("current")
                rec[f"{dimension}_recommended"] = spec.get("recommended")
                rec[f"{dimension}_evidence"] = spec.get("evidence")

        blocks = build_recommendation_blocks(
            rec, rec_id, with_actions=False, status_line=status_line,
            link_only=keep_pr_link,
        )
        # Prefer the row's own channel/ts; fall back to the click payload.
        target_channel = dismissed.get("slack_channel_id") or channel_id
        target_ts = dismissed.get("slack_message_ts") or (payload.get("message") or {}).get("ts")
        if not (target_channel and target_ts):
            logger.warning(f"No channel/ts to rewrite dismissed card for recommendation {rec_id}")
            return

        client.update_message(
            channel=target_channel,
            ts=target_ts,
            text=f"Right-Sizing Recommendation dismissed: {rec.get('workload')}",
            blocks=blocks,
        )
    except Exception:
        logger.exception("Failed to rewrite dismissed card for recommendation %s", rec_id)
