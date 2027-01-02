"""Celery task for running background chat sessions.

Background chats are triggered by webhooks (Grafana, Datadog) or manually,
and run without a WebSocket connection. They save to the database like
regular chats and appear in the frontend chat history.
"""

import asyncio
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from celery_config import celery_app
from langchain_core.messages import HumanMessage, SystemMessage
from utils.cache.redis_client import get_redis_client
from utils.log_sanitizer import sanitize
from utils.auth import waiting_yes
from utils.text.text_utils import fit_title
from utils.auth.stateless_auth import set_rls_context, get_org_id_for_user
from connectors.google_chat_connector.client import get_chat_app_client
from connectors.slack_connector.client import get_slack_client_for_user
from utils.db.connection_pool import db_pool
from chat.intake_limit import background_chat_has_room, consume_background_chat_slot
from chat.guardrail_block import was_guardrail_blocked
from chat.investigation_timeout import (
    investigation_soft_timeout_seconds,
    investigation_stale_after_seconds,
    investigation_timeout_label,
    investigation_timeout_seconds,
)
from chat.background.visualization_generator import update_visualization
from chat.background.continuation import (
    CONTINUE_SOURCE,
    ContinuationBlocked,
    give_back_continuation,
    is_continuation,
)
from chat.backend.constants import MAX_TOOL_OUTPUT_CHARS, INFRASTRUCTURE_TOOLS
from chat.backend.agent.utils.message_content import extract_text_from_content


logger = logging.getLogger(__name__)

# A question someone asked Aurora in Slack (routes/slack: _slack_run_metadata). On an
# incident it is not a run of the investigation: it does not take the incident's status,
# task id or RCA session, and does not run the org's on-incident actions again. So
# however it ends, the incident is as it was. The one thing it does: when the RCA is
# complete, the report is written again from the chat (_rca_is_complete).
SLACK_QUESTION_SOURCE = "slack"


def _json_safe_result(result: Any) -> Dict[str, Any]:
    """Coerce a Celery task return value into something the result backend can
    JSON-serialize.

    The background workflow runs a lot of async streaming; a cancelled task or
    stray object (e.g. ``asyncio.CancelledError``) can end up embedded in the
    result (typically inside ``tool_calls``). Celery then dies at result-encoding
    time with ``EncodeError: Object of type CancelledError is not JSON
    serializable`` — AFTER the task body ran, which orphans downstream side
    effects (like the Slack "Thinking…" update). Round-trip through json with a
    stringifying default so encoding can never fail; on any problem, fall back to
    a minimal status dict. Never raises.
    """
    if not isinstance(result, dict):
        return {"status": "completed"}
    try:
        # str default turns any non-serializable leaf (exceptions, objects) into
        # its repr instead of blowing up the encoder.
        return json.loads(json.dumps(result, default=str))
    except Exception:
        logger.warning("[BackgroundChat] Result not JSON-serializable; returning minimal status",
                       exc_info=True)
        # Preserve the few fields callers/telemetry rely on, coerced to safe types.
        safe: Dict[str, Any] = {}
        for key in ("session_id", "status", "error", "guardrail_blocked",
                    "slack_sent_early", "after_rca_dispatched", "action_notification_sent"):
            val = result.get(key)
            try:
                json.dumps(val)
                safe[key] = val
            except Exception:
                safe[key] = str(val)
        safe.setdefault("status", "completed")
        return safe



# ---------------------------------------------------------------------------
# Per-worker Agent singleton: avoids recreating PostgreSQLClient
# and LLMManager on every background chat task (~2s cold-start savings).
# ---------------------------------------------------------------------------
_worker_agent = None
_worker_agent_lock = threading.Lock()


def _get_worker_agent():
    """Return a cached Agent instance for the current worker process."""
    global _worker_agent
    if _worker_agent is None:
        with _worker_agent_lock:
            # Double-checked locking: prewarm thread and task thread can race here
            if _worker_agent is None:
                from chat.backend.agent.agent import Agent
                from chat.backend.agent.db import PostgreSQLClient

                pg = PostgreSQLClient()
                _worker_agent = Agent(
                    postgres_client=pg,
                    websocket_sender=None,
                    event_loop=None,
                    ctx_len=15,
                )
                logger.info("[BackgroundChat] Created per-worker singleton Agent")
    return _worker_agent


def _build_slack_progress_reporter(user_id: str, trigger_metadata: Optional[Dict[str, Any]], wf):
    """Reporter for the Slack placeholder, or None when this turn has no placeholder to edit."""
    meta = trigger_metadata or {}
    if meta.get("source") == "text" and meta.get("phone"):
        from chat.background.slack_progress import TextProgressReporter
        # Every 45 seconds: Linq's typing dots last about 85.
        return TextProgressReporter(user_id=user_id, channel=meta["phone"], message_ts=meta.get("chat_id") or "",
                                    workflow=wf, interval_seconds=45)
    # slack_button's placeholder says what is executing; a generic note would replace it
    if meta.get("source") != "slack":
        return None
    channel = meta.get("channel")
    message_ts = meta.get("thinking_message_ts")
    if not channel or not message_ts:
        return None
    if os.environ.get("SLACK_PROGRESS_UPDATES_ENABLED", "true").lower() in ("0", "false", "no"):
        return None
    try:
        from chat.background.slack_progress import SlackProgressReporter

        return SlackProgressReporter(user_id=user_id, channel=channel, message_ts=message_ts, workflow=wf)
    except Exception:
        logger.warning("[BackgroundChat] Could not set up Slack progress reporter", exc_info=True)
        return None


def _resolve_permitted_tools(user_id: str) -> Optional[set]:
    """Resolve permitted tools for background chats. Always fetches fresh from DB."""
    try:
        org_id = get_org_id_for_user(user_id)
        if not org_id:
            return None
        with db_pool.get_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[BackgroundChat:perms]")
                cur.execute(
                    "SELECT tool_key FROM org_tool_permissions WHERE org_id = %s AND enabled = true",
                    (org_id,),
                )
                return {row[0] for row in cur.fetchall()}
    except Exception as e:
        logger.warning("[BackgroundChat] Failed to fetch tool permissions: %s", e)
        return None


def _extract_tool_calls_for_viz(
    session_id: str,
    user_id: str,
    llm_context: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict]:
    """Extract infrastructure tool calls for visualization.

    Accepts a pre-loaded ``llm_context`` to avoid an extra SELECT on the happy
    path (``_ensure_llm_context_history`` already fetches the column).
    """
    try:
        if llm_context is None:
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cursor:
                    set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:ExtractToolCalls]")
                    cursor.execute(
                        """
                        SELECT llm_context_history
                        FROM chat_sessions
                        WHERE id = %s AND user_id = %s
                        """,
                        (session_id, user_id),
                    )
                    row = cursor.fetchone()
            if not row or not row[0]:
                logger.warning(f"[Visualization] No llm_context_history for session {session_id}")
                return []
            llm_context = row[0]
            if isinstance(llm_context, str):
                llm_context = json.loads(llm_context)

        tool_calls = []
        for msg in llm_context:
            if isinstance(msg, dict) and msg.get('name') in INFRASTRUCTURE_TOOLS:
                tool_calls.append({
                    'tool': msg.get('name'),
                    'output': str(msg.get('content', ''))[:MAX_TOOL_OUTPUT_CHARS]
                })

        return tool_calls

    except Exception:
        logger.exception(f"[Visualization] Failed to extract tool calls for session {session_id}")
        return []


def _ensure_llm_context_history(
    session_id: str, user_id: str
) -> Optional[List[Dict[str, Any]]]:
    """Return the session's llm_context_history, rebuilding from UI messages if empty.

    Returns the deserialized context list so the caller can skip a second DB
    read. Returns ``None`` when the session row is missing or on error.
    """
    from langchain_core.messages import AIMessage, ToolMessage
    from chat.backend.agent.utils.llm_context_manager import LLMContextManager
    from chat.backend.agent.utils.persistence.context_manager import ContextManager

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:EnsureLLMContext]")
                cursor.execute(
                    """
                    SELECT llm_context_history, messages
                    FROM chat_sessions
                    WHERE id = %s
                    """,
                    (session_id,),
                )
                row = cursor.fetchone()

        if not row:
            return None

        llm_context, ui_messages = row[0], row[1]
        if isinstance(llm_context, str):
            try:
                llm_context = json.loads(llm_context) if llm_context else []
            except (ValueError, TypeError) as e:
                logger.error(
                    f"[BackgroundChat] Malformed llm_context_history JSON for session {session_id}: {e}; treating as empty"
                )
                llm_context = []
        if llm_context:
            return llm_context

        if isinstance(ui_messages, str):
            try:
                ui_messages = json.loads(ui_messages) if ui_messages else []
            except (ValueError, TypeError) as e:
                logger.error(
                    f"[BackgroundChat] Malformed messages JSON for session {session_id}: {e}; cannot rebuild context"
                )
                return []
        if not ui_messages:
            return []

        logger.warning(
            f"[BackgroundChat] llm_context_history empty for session {session_id}; "
            f"rebuilding from UI messages as fallback"
        )

        rebuilt_messages: List[Any] = []
        for ui_msg in ui_messages:
            tool_calls_ui = ui_msg.get("toolCalls") or []
            if not tool_calls_ui:
                continue

            ai_tool_calls = []
            tool_messages: List[ToolMessage] = []
            for tc in tool_calls_ui:
                tool_call_id = tc.get("id")
                if not tool_call_id:
                    continue
                tool_name = tc.get("tool_name") or tc.get("name") or "unknown"
                try:
                    args = json.loads(tc["input"]) if isinstance(tc.get("input"), str) else (tc.get("input") or {})
                except (ValueError, TypeError):
                    args = {}
                ai_tool_calls.append({
                    "id": tool_call_id,
                    "name": tool_name,
                    "args": args,
                    "type": "tool_call",
                })
                output = tc.get("output")
                if output is None:
                    continue
                tool_messages.append(
                    ToolMessage(
                        content=str(output),
                        tool_call_id=tool_call_id,
                        name=tool_name,
                    )
                )

            if not ai_tool_calls:
                continue

            if ui_msg.get("sender") == "bot":
                ai_content = ui_msg.get("text") or ui_msg.get("content") or ""
            else:
                ai_content = ""
            rebuilt_messages.append(AIMessage(content=ai_content, tool_calls=ai_tool_calls))
            rebuilt_messages.extend(tool_messages)

        if not rebuilt_messages:
            return []

        # Bypass ContextManager.save_context_history's Redis dedup — a stale
        # hash from the lost async save would cause this forced rewrite to
        # no-op. We already know the DB column is empty, so write directly.
        saved = ContextManager._get_instance()._execute_actual_save(
            session_id, user_id, rebuilt_messages
        )
        if not saved:
            logger.error(
                f"[BackgroundChat] Forced rewrite of llm_context_history failed for session {session_id}"
            )
            return None
        logger.info(
            f"[BackgroundChat] Rebuilt llm_context_history for session {session_id} "
            f"with {len(rebuilt_messages)} synthetic messages"
        )
        return [LLMContextManager.serialize_message(m) for m in rebuilt_messages]

    except Exception:
        logger.exception(
            f"[BackgroundChat] Failed to ensure llm_context_history for session {session_id}"
        )
        return None


# RCA sources that use rca_context in system prompt. Not "text": a person's
# question by text is answered as in the web chat, not investigated as an alert.
_RCA_SOURCES = {'cloudwatch', 'sentry', 'grafana', 'datadog', 'netdata', 'splunk', 'elastic', 'slack', 'teams', 'google_chat', 'pagerduty', 'dynatrace', 'jenkins', 'cloudbees', 'spinnaker', 'newrelic', 'chat', 'opsgenie', 'incidentio', 'jira', 'servicenow', 'gcpmonitoring', 'ocimonitoring', 'vercel', 'railway', 'action',
                # A monitor asked for on the Monitoring page: it investigates with
                # everything an RCA has (services/detection/requests.py).
                'monitor_request',
                # A scheduled look into a standing question: the RCA's rules and the
                # connected integrations' skills (services/detection/questions.py).
                'monitor_question',
                # The writer of a monitor's checks: the connected integrations' skills,
                # to find and run the commands it saves (services/actions/monitor_checks.py).
                'monitor_checks',
                # The run that makes monitors after discovery: the connected integrations' skills,
                # to see what runs and what already has an alert (services/actions/auto_monitors.py).
                'auto_monitors'}

def _monitor_model_for_run() -> str:
    """Model for a monitor Action run: MONITOR_MODEL, else Haiku where the provider mode has it."""
    from chat.backend.agent.llm import ModelConfig
    from chat.backend.agent.monitor_model import pick_monitor_model

    return pick_monitor_model(
        os.getenv("MONITOR_MODEL"),
        os.getenv("LLM_PROVIDER_MODE"),
        os.getenv("MAIN_MODEL"),
        ModelConfig.memory_selector_model,
    )


def _connector_limit(trigger_metadata: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """The run's connector limit, as arguments for its summary task.

    Empty for a run without one: a worker still on the previous version while
    an upgrade rolls out does not know the argument, and would drop the report.
    """
    access_as = (trigger_metadata or {}).get("access_as")
    return {"access_as": access_as} if access_as == "general_viewer" else {}


def _loggable_trigger(trigger_metadata: Optional[Dict[str, Any]]) -> Any:
    """trigger_metadata as it may appear in a log line: a texter's phone number is masked."""
    from utils.notifications.text_service import loggable_trigger
    return loggable_trigger(trigger_metadata)


_GUARDRAIL_BLOCKED_MSG = 'Action blocked by safety guardrails'
_GUARDRAIL_USER_MSG = (
    "Your message was blocked by our safety system. Please rephrase your request."
)
_ACTION_GUARDRAIL_USER_MSG = (
    "This action was blocked by safety guardrails. "
    "The instructions may need to be rephrased to pass input validation."
)
# Last-resort reply when the workflow finished (or crashed) without leaving any
# assistant text — used only so a chat "Thinking…" placeholder is never orphaned.
_CHAT_ERROR_FALLBACK = (
    "Sorry — I hit an error finishing that request. Please try again."
)
# OOM and eviction are SIGKILL, so the task finally block never runs. The stall
# sweep is the only thing left that can replace the "Thinking…" placeholder.
_WORKER_LOST_REPLY = (
    "Sorry — this request stopped before I could finish. Please try again."
)

# Initialize Redis client at module load time - fails if Redis is unavailable
_redis_client = get_redis_client()
if _redis_client is None:
    raise RuntimeError("Redis client is unavailable. Check REDIS_URL configuration.")


def is_background_chat_allowed(user_id: str) -> bool:
    """True when this user may start another non-alert background investigation.

    Redis counter over a fixed 5-minute window. Override the cap with
    BACKGROUND_CHAT_RATE_LIMIT_MAX (default 20, clamped to 1–1000).

    Covers housekeeping and user-requested runs (actions, team routing,
    postmortems, chat-triggered RCAs). Alert-driven RCAs do not use it: they go
    through ``rca_dispatch.dispatch_alert_rca``, which has its own per-org
    budget and queues instead of dropping, so neither starves the other.
    """
    return consume_background_chat_slot(user_id, _redis_client)


def has_background_chat_room(user_id: str, keep: int = 0) -> bool:
    """True while this user is under that cap with *keep* slots to spare. Asking takes no slot."""
    return background_chat_has_room(user_id, _redis_client, keep)


def _get_connected_integrations(user_id: str) -> Dict[str, bool]:
    """Check which integrations are connected for a user.

    Delegates to SkillRegistry as the single source of truth for connection
    checks, avoiding drift between hardcoded checks here and SKILL.md
    connection_check definitions.
    """
    try:
        from chat.backend.agent.skills.registry import SkillRegistry
        registry = SkillRegistry.get_instance()
        connected_ids = registry.get_connected_skill_ids(user_id)
        integrations = {skill_id: True for skill_id in connected_ids}
        logger.info("[BackgroundChat] Connected integrations via SkillRegistry: %s", list(integrations.keys()))
        return integrations
    except Exception as e:
        logger.warning("[BackgroundChat] SkillRegistry check failed, returning empty: %s", e)
        return {}


def _build_rca_context(
    user_id: str,
    trigger_metadata: Optional[Dict[str, Any]] = None,
    provider_preference: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Build RCA context dict for background chats.

    This context is passed to State and used by prompt_builder to inject
    RCA instructions into the system prompt (not the user message).

    Single source of truth: cloud providers come from user_connections
    (role-based, always valid), integrations come from SkillRegistry
    (credential-validated). The agent only sees providers that actually work.

    Returns:
        Dict with source, providers, integrations, etc. or None if not an RCA source.
    """
    source = (trigger_metadata or {}).get('source', '').lower()
    if source not in _RCA_SOURCES:
        return None

    logger.info(f"[BackgroundChat] Building RCA context for source: {source}")

    # Get verified integrations from SkillRegistry (single source of truth)
    integrations = _get_connected_integrations(user_id)

    # Build verified providers list: cloud providers (role-based auth) +
    # SkillRegistry-validated integrations. Never show unverified providers.
    _cloud_providers = {'aws', 'gcp', 'azure', 'ovh', 'scaleway', 'oci'}
    verified_cloud = []
    if not provider_preference:
        try:
            from utils.auth.stateless_auth import get_connected_providers
            all_db_providers = get_connected_providers(user_id)
            verified_cloud = [p for p in all_db_providers if p.lower() in _cloud_providers]
        except Exception as e:
            logger.warning(f"[BackgroundChat] Failed to fetch cloud providers: {e}")
    else:
        verified_cloud = [p for p in provider_preference if p.lower() in _cloud_providers]

    providers = sorted(set(verified_cloud + list(integrations.keys())))

    logger.info(f"[BackgroundChat] User {user_id} verified providers: {providers}, integrations: {list(integrations.keys())}")

    return {
        'source': source,
        'providers': providers,
        'integrations': integrations,
        'trigger_metadata': trigger_metadata,
        'user_id': user_id,
    }


class OwnerRemoved(RuntimeError):
    """The run was queued for someone who has since left the organization it was queued in."""


def _refuse_a_removed_owner(user_id: str, session_id: str) -> None:
    """A run queued for someone who has since left the organization does not start.

    Removed, it would act with the organization's connections for a person who
    is no longer in it. Moved to another organization, it would run what was
    asked in the first one with the second one's connections. Raised inside
    the run, so the error path closes the session, the incident and the action
    run. A run that was already going is not stopped: it finishes and its
    result stays with the organization.
    """
    from utils.auth.stateless_auth import account_is_gone, get_org_id_for_user

    # Read from the account, which also replaces what this worker remembered:
    # everything the run does next resolves the organization from there.
    org_id = get_org_id_for_user(user_id, fresh=True)
    if not org_id:
        # Asked only now: asked first, a removal between the two reads left no
        # organization to compare and the run started. A read that failed is
        # not a removal.
        if account_is_gone(user_id):
            raise OwnerRemoved("The account this run was queued for has been removed")
    elif _session_org(session_id, user_id, org_id) not in (org_id, _UNKNOWN_ORG):
        raise OwnerRemoved("The account this run was queued for is no longer in the organization it was queued in")


_UNKNOWN_ORG = object()


def _session_org(session_id: str, user_id: str, org_id: str):
    """The organization the run's chat belongs to, as *org_id* can see it.

    Every run is queued with a chat that already exists. None when the chat is
    not in *org_id* (a move deletes it or leaves it out of sight), and
    ``_UNKNOWN_ORG`` when it could not be read: a failed lookup is not a move.
    """
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            set_rls_context(cursor, conn, user_id, org_id=org_id, log_prefix="[BackgroundChat:Owner]")
            cursor.execute("SELECT org_id FROM chat_sessions WHERE id = %s", (session_id,))
            row = cursor.fetchone()
            return row[0] if row else None
    except Exception:
        logger.warning("[BackgroundChat] Could not read the organization of session %s", session_id, exc_info=True)
        return _UNKNOWN_ORG


def _end_refused_run(incident_id: str, user_id: str, is_continued: bool, owns_rca: bool = True) -> str:
    """Close the incident of a run that was refused before it claimed the RCA.

    The partial-report path would find no claim and take the RCA for finished,
    leaving the incident running. A continuation is given back, so the earlier
    report stands; a first run has no report and fails. A follow-up chat does
    not own the investigation: its incident stays as it is.
    """
    if not owns_rca:
        return REPORTED
    if not is_continued:
        return UNSUMMARIZED
    give_back_continuation(incident_id, user_id)
    _close_continue_notice(user_id, incident_id)
    return REPORTED


def _close_continue_notice(user_id: str, incident_id: str) -> None:
    """A Slack click marked the card and its thread as continuing; nothing ran."""
    try:
        from utils.notifications.slack_notification_service import finish_continue_notice
        finish_continue_notice(user_id, {"incident_id": incident_id}, blocked=True)
    except Exception:
        logger.debug("[BackgroundChat] Could not close the continuation notice", exc_info=True)


# Captured at import, after celery_config has loaded dotenv. Celery bakes
# these into the task and will not re-read the env later.
_INVESTIGATION_HARD_TIMEOUT = investigation_timeout_seconds()
_INVESTIGATION_SOFT_TIMEOUT = investigation_soft_timeout_seconds()


@celery_app.task(
    bind=True,
    name="chat.background.run_background_chat",
    time_limit=_INVESTIGATION_HARD_TIMEOUT,  # Hard kill. Default is one hour.
    soft_time_limit=_INVESTIGATION_SOFT_TIMEOUT,  # Raises a minute earlier so the incident can be marked failed.
    acks_late=True,
    reject_on_worker_lost=True,
)
def run_background_chat(
    self,
    user_id: str,
    session_id: str,
    initial_message: str,
    trigger_metadata: Optional[Dict[str, Any]] = None,
    provider_preference: Optional[List[str]] = None,
    incident_id: Optional[str] = None,
    send_notifications: bool = True,
    mode: str = "ask",
    rail_text: Optional[str] = None,
) -> Dict[str, Any]:
    """Run a chat session in the background without WebSocket.

    This task creates a complete chat workflow that:
    - Uses the specified mode (default "ask" for read-only, "agent" for execution)
    - Sets is_background=True to skip confirmations and user questions
    - Saves all messages to the database (same as regular chats)
    - Appears in the frontend chat history
    - Times out at INVESTIGATION_TIMEOUT_SECONDS (default one hour)

    Args:
        user_id: The user ID to run the chat for
        session_id: The chat session ID (should be pre-created or will be auto-created)
        initial_message: The prompt/question to send to the agent
        trigger_metadata: Optional metadata about what triggered this chat
            e.g., {"source": "grafana", "alert_id": "abc123"}
        provider_preference: Cloud providers to use, defaults to user's configured providers
        mode: Chat mode - "ask" for read-only (default), "agent" for execution
        rail_text: Optional user-authored subset of the initial_message to evaluate
            with the input guardrail rail. When triggers synthesize a large prompt
            around a webhook payload (e.g. PagerDuty incident title + description),
            only the externally-controlled fields should be checked for prompt
            injection; the internal instruction scaffolding should not. When
            omitted, falls back to initial_message (legacy behavior).

    Returns:
        Dict with session_id, status, and any error information
    """
    from celery.exceptions import SoftTimeLimitExceeded
    
    # Deduplication guard: acks_late=True can cause Redis to redeliver the same task
    # to the worker while it's still running. Use a Redis SETNX lock on the task ID.
    _dedup_key = f"celery:dedup:{self.request.id}"
    _dedup_redis = None
    _dedup_acquired = False
    try:
        _dedup_redis = celery_app.backend.client
        _acquired = _dedup_redis.set(_dedup_key, "1", nx=True, ex=_INVESTIGATION_HARD_TIMEOUT)
        if not _acquired:
            logger.warning(f"[BackgroundChat] DEDUP: Task {self.request.id} already running, skipping duplicate execution")
            return {"session_id": session_id, "status": "deduplicated", "error": None}
        _dedup_acquired = True
    except Exception as _dedup_err:
        logger.warning(f"[BackgroundChat] DEDUP check failed (proceeding anyway): {_dedup_err}")

    # A question that waited so long for a worker that the sweep answered for it:
    # its chat has gone to the next question, and the two must not run together.
    if (trigger_metadata or {}).get("source") in ("text", SLACK_QUESTION_SOURCE):
        if _turn_is_over(session_id, user_id, trigger_metadata.get("turn")):
            logger.warning("[BackgroundChat] Session %s: this question's turn is over, not starting it", session_id)
            _answer_for_unstarted_question(user_id, session_id, trigger_metadata)
            return {"session_id": session_id, "status": "superseded", "error": None}

    # Block until prewarm completes (avoids cold-start on first task after child fork)
    from celery_config import _prewarm_ready
    _prewarm_ready.wait(timeout=30)

    if (trigger_metadata or {}).get("source") == "text":
        # One thought often comes as several texts: they are one question.
        try:
            from utils.notifications import text_service, text_turns
            text_service.show_typing(trigger_metadata.get("chat_id"))
            initial_message = "\n".join([initial_message, *text_turns.gather(session_id, trigger_metadata.get("turn"))])
            # Saved even if its answer reads like the last one: ContextManager skips a save that ends on the same words.
            text_turns.store.remember(f"aurora:save_hash:{session_id}", "", 1)
        except Exception:
            logger.exception("[BackgroundChat] Could not read the texts waiting for session %s", session_id)

    logger.info(f"[BackgroundChat] Starting for user {user_id}, session {session_id}")
    logger.info(f"[BackgroundChat] Trigger: {_loggable_trigger(trigger_metadata)}")
    _remember_reply_target(session_id, user_id, trigger_metadata)

    # Eagerly persist the initial user message so it's visible in the UI immediately (opt-in)
    if os.environ.get("DISPLAY__RCA_USER_MSG", "").lower() in ("1", "true", "yes"):
        try:
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cursor:
                    set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:EagerMsg]")
                    cursor.execute("SELECT messages FROM chat_sessions WHERE id = %s", (session_id,))
                    row = cursor.fetchone()
                    messages = row[0] if row and row[0] else []
                    if isinstance(messages, str):
                        messages = json.loads(messages)
                    if not isinstance(messages, list):
                        messages = []
                    has_user_message = any(
                        isinstance(m, dict) and m.get("sender") == "user"
                        for m in messages
                    )
                    if not has_user_message:
                        existing_numbers = [
                            int(m.get("message_number", 0))
                            for m in messages
                            if isinstance(m, dict)
                        ]
                        next_num = max(existing_numbers, default=0) + 1
                        messages.append({
                            "sender": "user",
                            "text": initial_message,
                            "message_number": next_num,
                        })
                        cursor.execute(
                            "UPDATE chat_sessions SET messages = %s::jsonb WHERE id = %s",
                            (json.dumps(messages), session_id),
                        )
                conn.commit()
        except Exception as e:
            logger.warning(f"[BackgroundChat] Failed to eagerly persist user message: {e}")
    
    completed_successfully = False
    # The reply that must be sent as it is (a block, an error), whatever the session holds.
    _forced_reply = None
    # Tracks whether a chat reply (Slack/Google Chat) has been delivered so the
    # finally block can guarantee the "Thinking…" placeholder is never orphaned
    # if the happy-path send is skipped (task crash, cancellation, serialization).
    _chat_reply_sent = False
    _access_token = None

    try:
        is_action_source = (trigger_metadata or {}).get('source') == 'action'
        is_question = (trigger_metadata or {}).get('source') == SLACK_QUESTION_SOURCE
        # The run that owns the incident's RCA: the primary one, or a user's
        # request to continue it. Follow-up chats in the session are not.
        is_continued = is_continuation(trigger_metadata)
        owns_rca = send_notifications or is_continued
        _refuse_a_removed_owner(user_id, session_id)
        # A failed start update has to raise so the error path marks the run failed.
        _run_id = (trigger_metadata or {}).get("run_id")
        if _run_id:
            from services.actions.executor import mark_action_run_started
            mark_action_run_started(_run_id, user_id)
        # This user stays the one for credentials and the session. Connectors are
        # checked as a general viewer for a Slack sender with no Aurora account,
        # and as the Aurora team for a run Aurora started.
        from utils.auth.connector_access import push_connector_access, run_access
        _pinned_access = run_access(user_id, trigger_metadata)
        if _pinned_access is not None:
            _access_token = push_connector_access(_pinned_access)
            logger.info(
                "[BackgroundChat] Connector access checked as %s for session %s",
                _pinned_access.checked_as(), session_id,
            )

        # Link session and Celery task ID to incident if provided

        if incident_id:
            _should_notify_investigation_started = False
            try:
                with db_pool.get_admin_connection() as conn:
                    with conn.cursor() as cursor:
                        rls_org_id = set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat]")
                        if not rls_org_id:
                            logger.error("[BackgroundChat] Cannot resolve org_id for user %s, skipping incident linking", user_id)
                            raise ValueError(f"Missing org_id for user {user_id}")
                    # Ensure chat_sessions.incident_id is set (single source of truth)
                    # RLS already set on this conn at line above
                    with conn.cursor() as cursor:
                        cursor.execute(
                            "UPDATE chat_sessions SET incident_id = %s WHERE id = %s AND incident_id IS NULL",
                            (incident_id, session_id)
                        )
                    conn.commit()

                    # Action-triggered chats must not overwrite the RCA session on the incident,
                    # and neither must a question asked in Slack.
                    if not is_action_source and not is_question:
                        # Store session ID and Celery task ID (if not already set by webhook handler)
                        # RLS already set on this conn at line above
                        with conn.cursor() as cursor:
                            # First check if there's already a task ID set
                            cursor.execute(
                                "SELECT rca_celery_task_id FROM incidents WHERE id = %s",
                                (incident_id,)
                            )
                            row = cursor.fetchone()
                            existing_task_id = row[0] if row and row[0] else None

                            if existing_task_id and existing_task_id != self.request.id:
                                logger.warning(
                                    f"[BackgroundChat] Incident {incident_id} already has task ID {existing_task_id}, "
                                    f"but this task is {self.request.id}. This may indicate a race condition or duplicate RCA start."
                                )

                            # Only update aurora_chat_session_id when this task owns the RCA
                            if not existing_task_id or existing_task_id == self.request.id:
                                cursor.execute(
                                    """UPDATE incidents 
                                       SET aurora_chat_session_id = %s, 
                                           rca_celery_task_id = COALESCE(rca_celery_task_id, %s)
                                       WHERE id = %s""",
                                    (session_id, self.request.id, incident_id)
                                )
                            else:
                                logger.warning(
                                    "[BackgroundChat] Skipping aurora_chat_session_id overwrite for incident %s; RCA task %s already owns it",
                                    incident_id,
                                    existing_task_id,
                                )
                            if owns_rca:
                                # Marks this task as the one running the RCA, so an
                                # early stop is reported once, and never for a
                                # follow-up chat or after the run has finished.
                                cursor.execute(
                                    "UPDATE incidents SET rca_run_task_id = %s WHERE id = %s",
                                    (self.request.id, incident_id),
                                )
                            conn.commit()

                            if existing_task_id:
                                logger.info(
                                    f"[BackgroundChat] Linked session {session_id} to incident {incident_id} "
                                    f"(task ID already set to {existing_task_id})"
                                )
                            else:
                                logger.info(
                                    f"[BackgroundChat] Linked session {session_id} and task {self.request.id} to incident {incident_id}"
                                )
                    else:
                        logger.info(f"[BackgroundChat] Action session {session_id} linked to incident {incident_id} (aurora_chat_session_id not overwritten)")

                    # Actions should not touch incident status or dispatch further on_incident actions.
                    # A question asked in Slack starts no investigation either.
                    if not is_action_source and not is_question:
                        # Set incident aurora_status to running and stamp the moment
                        # the worker actually picked up the task. Used by the SRE
                        # metrics dashboard to compute pickup latency (MTTD as
                        # "time from webhook arrival to investigation start"). We
                        # COALESCE so a retry doesn't overwrite the original pickup.
                        pickup_at = datetime.now()
                        # RLS already set on this conn at line above
                        with conn.cursor() as cursor:
                            cursor.execute(
                                """UPDATE incidents
                                   SET aurora_status = %s,
                                       investigation_started_at = COALESCE(investigation_started_at, %s),
                                       updated_at = %s
                                   WHERE id = %s""",
                                ("running", pickup_at, pickup_at, incident_id),
                            )
                            conn.commit()
                            logger.info(f"[BackgroundChat] Set incident {incident_id} aurora_status to 'running' at start of RCA")

                        # Record lifecycle event for RCA start
                        try:
                            # RLS already set on this conn at line above
                            with conn.cursor() as cursor:
                                cursor.execute(
                                    """INSERT INTO incident_lifecycle_events
                                       (incident_id, user_id, org_id, event_type, new_value)
                                       VALUES (%s, %s, %s, %s, %s)""",
                                    (incident_id, user_id, rls_org_id,
                                     'rca_continued' if is_continued else 'rca_started', 'running')
                                )
                                conn.commit()
                                logger.info(f"[BackgroundChat] Recorded lifecycle event 'rca_started' for incident {incident_id}")
                        except Exception as le:
                            logger.error(f"[BackgroundChat] Failed to record lifecycle event 'rca_started' for incident {incident_id}: {le}")

                        # Dispatch on_incident actions for this incident (fire-and-forget)
                        source = trigger_metadata.get('source', '') if trigger_metadata else ''
                        # Prevent infinite loops: actions must not trigger other on_incident actions.
                        # A continuation is the same incident; its actions already ran.
                        if source and source not in ('action', CONTINUE_SOURCE):
                            try:
                                from services.actions.executor import dispatch_on_incident_actions
                                dispatch_on_incident_actions(user_id, str(incident_id), timing='immediate')
                            except Exception:
                                logger.debug("[BackgroundChat] Failed to dispatch on_incident actions")

                        # Send investigation started notifications via centralized dispatcher
                        _should_notify_investigation_started = send_notifications
            except Exception as e:
                logger.error(f"[BackgroundChat] Failed to link session to incident: {e}")

            # FUTURE (root-cause dedup, build-order step 4 — needs maintainer sign-off
            # plus shadow-mode precision data before building): pre-investigation
            # early exit. This is the single choke point covering all RCA
            # producers, so the gate belongs here, before
            # notify_investigation_started. Shape: if the incident's
            # alert_metadata carries a correlation_hint (stamped by
            # apply_correlation_outcome in live mode) and a future flag allows,
            # call run_recurrence_check(..., decision_point="before"); on a fold,
            # set the child to status='analyzed', aurora_status='complete'
            # (layer-2 requirement) and early-return like the before_llm_call
            # hook block below. All plumbing already exists: the
            # recurrence_verdicts.decision_point column, the before-variant
            # prompt input block, the shared fold_incident, and the hint.
            if _should_notify_investigation_started:
                try:
                    from utils.notifications.dispatcher import notify_investigation_started
                    notify_investigation_started(user_id, incident_id)
                except Exception as e:
                    logger.warning(f"[BackgroundChat] Failed to send investigation started notification: {e}")
        
        # Hook: check if LLM call is allowed
        from utils.hooks import get_hook
        from utils.auth.stateless_auth import get_org_id_for_user as _get_org
        _hook_org_id = _get_org(user_id) if user_id else None
        hook_allowed, hook_message = get_hook("before_llm_call")(_hook_org_id, user_id)
        if not hook_allowed:
            logger.warning(f"[BackgroundChat] Hook blocked for user {user_id}: {hook_message}")
            if incident_id and not is_action_source and not is_question:
                try:
                    with db_pool.get_admin_connection() as conn:
                        with conn.cursor() as cursor:
                            set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:HookBlocked]")
                            cursor.execute(
                                "UPDATE incidents SET aurora_status = %s, updated_at = %s WHERE id = %s",
                                ('hook_blocked', datetime.now(timezone.utc), incident_id),
                            )
                        conn.commit()
                        logger.info(f"[BackgroundChat] Set incident {incident_id} aurora_status to 'hook_blocked'")
                except Exception as hb_err:
                    logger.error(f"[BackgroundChat] Failed to set hook_blocked status for incident {incident_id}: {hb_err}")
                from utils.notifications import person_alerts
                person_alerts.concluded(user_id, {"incident_id": incident_id}, failed=True)
            return {"session_id": session_id, "status": "hook_blocked", "error": hook_message}

        # Send action started notification after hook gate passes
        if is_action_source:
            try:
                from utils.notifications.dispatcher import notify_action_started
                notify_action_started(user_id, trigger_metadata, session_id)
            except Exception as e:
                logger.warning(f"[BackgroundChat] Failed to send action started notification: {e}")

        # Run the async workflow in the sync Celery context
        logger.info(f"[BackgroundChat] Starting workflow execution for session {session_id}, incident {incident_id}")
        from chat.background.liveness import run_watched
        try:
            # The heartbeat tells the cleanup sweep this worker is alive; the
            # watchdog stops the run if it stops making progress. A stall raises
            # InvestigationStalled into the error path below.
            result = run_watched(
                _execute_background_chat(
                    user_id=user_id,
                    session_id=session_id,
                    initial_message=initial_message,
                    trigger_metadata=trigger_metadata,
                    provider_preference=provider_preference,
                    incident_id=incident_id,
                    mode=mode,
                    rail_text=rail_text,
                    send_notifications=send_notifications,
                ),
                session_id,
                user_id,
                turn=(trigger_metadata or {}).get("turn"),
            )
        except Exception as e:
            logger.error(f"[BackgroundChat] Exception in asyncio.run(_execute_background_chat): {e}", exc_info=True)
            raise
        
        completed_successfully = True
        logger.info(f"[BackgroundChat] Workflow execution completed for session {session_id}")
        
        # Update session status to completed
        _update_session_status(session_id, "completed", user_id=user_id)
        
        # Update incident status to analyzed if incident_id provided
        # (may already be done inside _execute_background_chat as crash protection)
        if incident_id and not is_action_source and not is_question:
            # Clear the Celery task ID since we're done
            try:
                with db_pool.get_admin_connection() as conn:
                    with conn.cursor() as cursor:
                        set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:ClearTaskID]")
                        cursor.execute(
                            "UPDATE incidents SET rca_celery_task_id = NULL WHERE id = %s AND rca_celery_task_id IS NOT NULL",
                            (incident_id,)
                        )
                        # Usually already cleared by the finalize inside the run.
                        cursor.execute(
                            "UPDATE incidents SET rca_run_task_id = NULL WHERE id = %s AND rca_run_task_id = %s",
                            (incident_id, self.request.id)
                        )
                        conn.commit()
            except Exception as e:
                logger.warning(f"[BackgroundChat] Failed to clear task ID for incident {incident_id}: {e}")
            
            # Only update if still in 'running' (not already advanced by inner function)
            try:
                with db_pool.get_admin_connection() as conn:
                    with conn.cursor() as cursor:
                        set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:StatusCheck]")
                        cursor.execute("SELECT aurora_status FROM incidents WHERE id = %s", (incident_id,))
                        row = cursor.fetchone()
                        if row and row[0] == 'running':
                            _update_incident_status_and_aurora(incident_id, "analyzed", "summarizing", user_id=user_id)
            except Exception as e:
                logger.warning(f"[BackgroundChat] Failed to check/update incident status: {e}")

            # Post RCA-complete comment to linked JSM incident
            if (trigger_metadata or {}).get("source") == "opsgenie":
                try:
                    from routes.opsgenie.opsgenie_routes import _build_client_from_creds, _get_stored_opsgenie_credentials
                    jsm_creds = _get_stored_opsgenie_credentials(user_id)
                    if jsm_creds and jsm_creds.get("auth_type") == "jsm_basic":
                        jsm_client = _build_client_from_creds(jsm_creds)
                        if jsm_client and hasattr(jsm_client, "find_incident_for_alert"):
                            alert_title = (trigger_metadata or {}).get("alert_title", "")
                            issue_key = jsm_client.find_incident_for_alert(alert_title)
                            if issue_key:
                                summary = result.get("summary", "RCA complete. See Aurora for details.")
                                comment = f"Aurora RCA complete.\n\n{summary[:500]}" if len(str(summary)) > 10 else "Aurora RCA analysis complete."
                                frontend_url = os.getenv("FRONTEND_URL", "").rstrip("/")
                                if frontend_url and incident_id:
                                    comment += f"\n\nView in Aurora: {frontend_url}/incidents/{incident_id}"
                                jsm_client.add_comment_to_issue(issue_key, comment)
                                logger.info("[BackgroundChat] Posted RCA-complete comment to linked JSM incident")
                except Exception as e:
                    logger.debug(f"[BackgroundChat] Could not post JSM RCA-complete comment: {e}")

            # Determine severity from RCA if currently unknown
            try:
                _determine_severity_from_rca(incident_id, session_id, user_id)
            except (ImportError, ModuleNotFoundError) as e:
                error_msg = str(e)
                if 'langchain.schema' in error_msg or 'langchain_schema' in error_msg.lower():
                    logger.warning(
                        f"[BackgroundChat] Skipping severity determination due to langchain.schema compatibility issue. "
                        f"This is a known issue with langchain_openai 1.1.7 and langchain 1.2.6."
                    )
                else:
                    logger.error(f"[BackgroundChat] Failed to determine severity (import error): {e}")
            except Exception as e:
                logger.error(f"[BackgroundChat] Failed to determine severity: {e}")
            
            # Regenerate incident summary (skip if already enqueued by inner function)
            should_enqueue = False
            try:
                with db_pool.get_admin_connection() as conn:
                    with conn.cursor() as cursor:
                        set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:SumCheck]")
                        cursor.execute("SELECT aurora_status FROM incidents WHERE id = %s", (incident_id,))
                        row = cursor.fetchone()
                        should_enqueue = bool(row and row[0] != 'summarizing')
            except Exception:
                logger.warning("[BackgroundChat] Failed to check summarization state for incident %s", incident_id)

            if should_enqueue:
                try:
                    from chat.background.summarization import generate_incident_summary_from_chat
                    generate_incident_summary_from_chat.delay(
                        incident_id=incident_id,
                        user_id=user_id,
                        session_id=session_id,
                        # A continuation's report replaces the card of the run it continued.
                        announce_completion=owns_rca,
                        include_recorded_steps=is_continued,
                        finishes_rca=owns_rca,
                        **_connector_limit(trigger_metadata),
                    )
                except Exception:
                    logger.exception("[BackgroundChat] Failed to enqueue post-RCA summarization for incident %s", incident_id)
                    _update_incident_aurora_status(incident_id, "complete", user_id=user_id)
            
            # Generate final complete visualization
            try:
                if os.getenv("VISUALIZATION_ENABLED", "false").lower() != "true":
                    logger.info(f"[BackgroundChat] Visualization disabled; skipping final visualization for incident {incident_id}")
                else:
                    tool_calls = result.get('tool_calls', [])
                    logger.info(f"[BackgroundChat] Using {len(tool_calls)} tool calls from result for final visualization")

                    update_visualization.apply_async(kwargs={
                        'incident_id': incident_id,
                        'user_id': user_id,
                        'session_id': session_id,
                        'force_full': True,
                        'tool_calls_json': json.dumps(tool_calls) if tool_calls else None
                    })
                    logger.info(f"[BackgroundChat] Queued final visualization for incident {incident_id}")
            except Exception as e:
                logger.error(f"[BackgroundChat] Failed to generate final visualization: {e}")
        
        # Send response back to Slack if this was triggered from Slack
        # Skip if already sent inside _execute_background_chat (early send for lower latency)
        if trigger_metadata and trigger_metadata.get('source') in ['slack', 'slack_button']:
            if result.get('slack_sent_early'):
                _chat_reply_sent = True
            else:
                try:
                    # A blocked turn posts the block reply itself. The newest saved
                    # answer can belong to another turn of the same session.
                    slack_block = _GUARDRAIL_USER_MSG if result.get("guardrail_blocked") else None
                    # So can it when the run failed or saved no answer of its own.
                    if not slack_block and (result.get("workflow_succeeded") is False
                                            or result.get("answer_saved") is False):
                        slack_block = _CHAT_ERROR_FALLBACK
                    _forced_reply = slack_block
                    # Only treat as sent if a message was actually posted — a False
                    # return (e.g. no assistant text + no fallback) must still let the
                    # finally-block fallback fire so "Thinking…" isn't orphaned.
                    _chat_reply_sent = bool(_send_response_to_slack(
                        user_id, session_id, trigger_metadata, force_text=slack_block,
                    ))
                except Exception as e:
                    logger.error(f"[BackgroundChat] Failed to send response to Slack: {e}", exc_info=True)
        
        # Send response back to Google Chat if this was triggered from Google Chat
        if trigger_metadata and trigger_metadata.get('source') in ['google_chat', 'google_chat_button']:
            try:
                gchat_block = _GUARDRAIL_USER_MSG if result.get("guardrail_blocked") else None
                # Only treat as sent when a message was actually posted/updated, so
                # the finally-block fallback still fires (resolving "Thinking…") if
                # delivery was skipped (no space / no text / no client).
                _chat_reply_sent = bool(_send_response_to_google_chat(
                    user_id, session_id, trigger_metadata, force_text=gchat_block,
                ))
            except Exception as e:
                logger.error(f"[BackgroundChat] Failed to send response to Google Chat: {e}", exc_info=True)

        if trigger_metadata and trigger_metadata.get('source') == 'teams':
            try:
                teams_block = _GUARDRAIL_USER_MSG if result.get("guardrail_blocked") else None
                _chat_reply_sent = bool(_send_response_to_teams(
                    user_id, session_id, trigger_metadata, force_text=teams_block,
                ))
            except Exception as e:
                logger.error(f"[BackgroundChat] Failed to send response to Teams: {e}", exc_info=True)

        if trigger_metadata and trigger_metadata.get('source') == 'text':
            try:
                # A text conversation reuses its session, so the last saved answer can be
                # the one to the previous question: a blocked message, or a run that did
                # not finish, is said outright.
                said_outright = None
                if result.get("guardrail_blocked"):
                    said_outright = _GUARDRAIL_USER_MSG
                elif result.get("workflow_succeeded") is False or result.get("answer_saved") is False:
                    said_outright = _CHAT_ERROR_FALLBACK
                _forced_reply = said_outright
                # Tried early when an answer was saved: if that failed, the finally block tries once more.
                _chat_reply_sent = bool(result.get('slack_sent_early') if result.get('answer_saved') else _send_response_to_text(
                    user_id, session_id, trigger_metadata, force_text=said_outright,
                ))
            except Exception:
                logger.exception("[BackgroundChat] Failed to send response by text")
        
        if trigger_metadata and trigger_metadata.get('source') == 'action':
            if not result.get("action_notification_sent"):
                action_status = 'error' if result.get("guardrail_blocked") else 'success'
                action_error_msg = _GUARDRAIL_BLOCKED_MSG if result.get("guardrail_blocked") else None
                try:
                    from utils.notifications.dispatcher import notify_action_completed
                    notify_action_completed(user_id, trigger_metadata, session_id, status=action_status, error_message=action_error_msg)
                except Exception as e:
                    logger.warning(f"[BackgroundChat] Failed to send action notification (fallback): {e}")

        # Dispatch on_incident actions configured for after_rca timing.
        # Guarded: skip if already dispatched inside _execute_background_chat.
        if (not result.get('after_rca_dispatched') and incident_id and trigger_metadata
                and trigger_metadata.get('source') not in ('action', SLACK_QUESTION_SOURCE)):
            try:
                from services.actions.executor import dispatch_on_incident_actions
                dispatch_on_incident_actions(user_id, str(incident_id), timing='after_rca')
            except Exception:
                logger.debug("[BackgroundChat] Failed to dispatch after_rca actions")

        logger.info(f"[BackgroundChat] Completed for session {session_id}")
        
        return _json_safe_result(result)
    
    except SoftTimeLimitExceeded:
        timed_out_after = investigation_timeout_label()
        timeout_error = f"Background chat exceeded {timed_out_after} timeout"
        logger.error("[BackgroundChat] Timeout after %s for session %s", timed_out_after, session_id)
        _update_session_status(session_id, "failed", user_id=user_id)
        if incident_id and not is_action_source:
            if not is_question:  # the investigation's sub-agents are not the question's
                _mark_inflight_findings_failed(incident_id, user_id, f"parent task timed out after {timed_out_after}")
            # The RCA that gathered evidence ends with a partial report, not a
            # bare failure. A follow-up chat failing is not the investigation failing.
            ended = (
                _summarize_unfinished_investigation(
                    incident_id, user_id, session_id, "time_limit", run_task_id=self.request.id,
                ) if owns_rca else UNSUMMARIZED
            )
            if ended == UNSUMMARIZED and not is_question:
                _end_unsummarized_run(incident_id, user_id, is_continued)
                if send_notifications:
                    try:
                        from utils.notifications.dispatcher import notify_investigation_failed
                        notify_investigation_failed(
                            user_id,
                            incident_id,
                            error_message=f"Investigation timed out after {timed_out_after}",
                        )
                    except Exception:
                        logger.debug("[BackgroundChat] Failed to send investigation failed notification after timeout")
        if trigger_metadata and trigger_metadata.get('source') == 'action':
            try:
                from services.actions.executor import update_action_run_status
                failed = update_action_run_status(run_id=trigger_metadata['run_id'], status='error',
                                                  error_message=timeout_error, user_id=user_id)
            except Exception:
                failed = True
                logger.debug("Failed to update action run status after timeout")
            try:
                from utils.notifications.dispatcher import notify_action_completed
                if failed:  # not for a run whose result was already recorded and sent
                    notify_action_completed(user_id, trigger_metadata, session_id, status='error', error_message=timeout_error)
            except Exception:
                logger.debug("[BackgroundChat] Failed to send action completed notification after timeout")
        return {
            "session_id": session_id,
            "status": "failed",
            "error": timeout_error,
        }

    except Exception as e:
        logger.exception(f"[BackgroundChat] Failed for session {session_id}: {e}")
        _update_session_status(session_id, "failed", user_id=user_id)
        if incident_id and not is_action_source:
            if is_question:
                pass  # the investigation's sub-agents are not a question's
            elif not isinstance(e, OwnerRemoved):
                # A refused run started nothing: what is running is another run's.
                _mark_inflight_findings_failed(incident_id, user_id, f"parent task failed: {e}")
            from chat.background.liveness import InvestigationStalled

            # The RCA that gathered evidence ends with a partial report, whatever
            # stopped it. Follow-up chats, and runs with nothing to report, fail as before.
            reason = "stalled" if isinstance(e, InvestigationStalled) else "error"
            if isinstance(e, ContinuationBlocked):
                # Nothing ran: the earlier report stands and the attempt is returned.
                give_back_continuation(incident_id, user_id)
                _close_continue_notice(user_id, incident_id)
                ended = REPORTED
            elif isinstance(e, OwnerRemoved):
                ended = _end_refused_run(incident_id, user_id, is_continued, owns_rca)
            elif owns_rca:
                ended = _summarize_unfinished_investigation(
                    incident_id, user_id, session_id, reason, run_task_id=self.request.id,
                )
            else:
                ended = UNSUMMARIZED
            if ended == UNSUMMARIZED and not is_question:
                _end_unsummarized_run(incident_id, user_id, is_continued)
                if send_notifications:  # a follow-up chat failing is not the investigation failing
                    try:
                        from utils.notifications.dispatcher import notify_investigation_failed
                        notify_investigation_failed(user_id, incident_id, error_message=str(e))
                    except Exception:
                        logger.debug("[BackgroundChat] Failed to send investigation failed notification")
        if trigger_metadata and trigger_metadata.get('source') == 'action':
            try:
                from services.actions.executor import update_action_run_status
                failed = update_action_run_status(run_id=trigger_metadata['run_id'], status='error',
                                                  error_message=str(e), user_id=user_id)
            except Exception:
                failed = True
                logger.debug("Failed to update action run status during error handling")
            try:
                from utils.notifications.dispatcher import notify_action_completed
                if failed:  # not for a run whose result was already recorded and sent
                    notify_action_completed(user_id, trigger_metadata, session_id, status='error', error_message=str(e))
            except Exception:
                logger.debug("[BackgroundChat] Failed to send action completed notification during error handling")
        return {
            "session_id": session_id,
            "status": "failed",
            "error": str(e),
        }
    
    finally:
        if _access_token is not None:
            from utils.auth.connector_access import pop_connector_access
            pop_connector_access(_access_token)
        from services.actions.monitor_fixer import fixer_finished, is_fixer
        if is_fixer(trigger_metadata):
            # A fixer that ended, however it ended (refused, failed, timed out), lets the next
            # one start. One whose worker died is let go after an hour.
            fixer_finished(user_id, trigger_metadata.get('action_id'), trigger_metadata.get('fix'))
        # Guarantee the chat "Thinking…" placeholder is always resolved. If the
        # happy-path send was skipped (task crash, cancellation, result
        # serialization failure), post a best-effort reply here so a Slack/
        # Google Chat mention never hangs on "Thinking…" forever.
        try:
            src = (trigger_metadata or {}).get("source")
            # A failed run (an error, a timeout, a stall) may have saved a partial
            # draft; that is not the answer, so the error is sent instead. A run
            # that finished but could not post still sends what it saved.
            _fallback_kwargs = (
                {"fallback_text": _CHAT_ERROR_FALLBACK} if completed_successfully and not _forced_reply
                else {"force_text": _forced_reply or _CHAT_ERROR_FALLBACK}
            )
            if src in ("slack", "slack_button") and not _chat_reply_sent:
                logger.warning("[BackgroundChat] Reply not sent on happy path for session %s; "
                               "sending fallback so Slack isn't stuck on 'Thinking…'", session_id)
                _send_response_to_slack(
                    user_id, session_id, trigger_metadata,
                    **_fallback_kwargs,
                )
            elif src in ("google_chat", "google_chat_button") and not _chat_reply_sent:
                logger.warning("[BackgroundChat] Reply not sent on happy path for session %s; "
                               "sending fallback so Google Chat isn't stuck on 'Thinking…'", session_id)
                _send_response_to_google_chat(
                    user_id, session_id, trigger_metadata,
                    **_fallback_kwargs,
                )
            elif src == "teams" and not _chat_reply_sent:
                logger.warning(
                    "[BackgroundChat] Reply not sent on happy path for session %s; "
                    "sending fallback so Teams isn't stuck on 'Thinking…'",
                    session_id,
                )
                _send_response_to_teams(
                    user_id, session_id, trigger_metadata,
                    **_fallback_kwargs,
                )
            elif src == "text" and not _chat_reply_sent:
                logger.warning(
                    "[BackgroundChat] Reply not sent on happy path for session %s; "
                    "sending fallback so the text is not left unanswered",
                    session_id,
                )
                _send_response_to_text(
                    user_id, session_id, trigger_metadata,
                    **_fallback_kwargs,
                )
            elif src == "team_routing" and trigger_metadata.get("opening"):
                from utils.notifications import person_alerts
                person_alerts.finish(user_id, trigger_metadata)
            elif src == "team_routing":
                # A text held for this run that it sent to nobody, and did not
                # decide to send to nobody, goes to everyone.
                from utils.notifications import text_routing
                text_routing.finish((trigger_metadata or {}).get("incident_id"))
                # The same for the finding laptops are told about.
                from services.laptop import finding_routes
                finding_routes.finish(user_id, (trigger_metadata or {}).get("incident_id"))
        except Exception as _final_reply_err:
            logger.error("[BackgroundChat] Fallback chat reply failed for session %s: %s",
                         session_id, _final_reply_err, exc_info=True)

        # Release dedup lock so Celery retries can re-acquire after failure
        if _dedup_acquired and _dedup_redis is not None:
            try:
                _dedup_redis.delete(_dedup_key)
            except Exception as dedup_cleanup_err:
                logger.debug(
                    "[BackgroundChat] Failed to release dedup key %s: %s",
                    _dedup_key,
                    dedup_cleanup_err,
                )
        # Safety net: ensure session is never left in in_progress state
        if not completed_successfully:
            try:
                with db_pool.get_admin_connection() as conn:
                    with conn.cursor() as cursor:
                        set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:FinallyCleanup]")
                        cursor.execute(
                            "UPDATE chat_sessions SET status = 'failed', updated_at = %s WHERE id = %s AND status = 'in_progress'",
                            (datetime.now(), session_id)
                        )
                        if cursor.rowcount > 0:
                            conn.commit()
                            logger.warning(f"[BackgroundChat] Finally block marked session {session_id} as failed")
                            _propagate_suggestion_status(session_id, "failed")
                            _save_queued_alerts(user_id, session_id)
            except Exception as cleanup_err:
                logger.error(f"[BackgroundChat] Failed to cleanup session {session_id}: {cleanup_err}")

            if trigger_metadata and trigger_metadata.get('source') == 'action':
                try:
                    with db_pool.get_admin_connection() as conn:
                        with conn.cursor() as cursor:
                            set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:ActionCleanup]")
                            cursor.execute(
                                "UPDATE action_runs SET status = 'error', completed_at = NOW(), "
                                "error = 'Background chat did not complete successfully' "
                                "WHERE id = %s AND status = 'running'",
                                (trigger_metadata['run_id'],)
                            )
                            if cursor.rowcount > 0:
                                conn.commit()
                                logger.warning("[BackgroundChat] Finally block marked action run as error")
                                # Its checks may start another run (never raises).
                                from services.actions.monitor_wake import after_run as release_checks
                                release_checks(user_id, trigger_metadata.get('action_id'),
                                               trigger_metadata['run_id'], failed=True)
                except Exception:
                    logger.debug("Failed to mark action run as error in finally block")

        # One question at a time per conversation, by text or in Slack: this one is
        # saved and answered, or has failed for good, so the next one waiting may start. Last of all:
        # starting it reopens the chat, which the cleanup above would take for this
        # run's and fail.
        if (trigger_metadata or {}).get("source") in ("text", SLACK_QUESTION_SOURCE):
            try:
                from utils.notifications import text_turns
                text_turns.done(session_id, trigger_metadata.get("turn"))
            except Exception:
                logger.exception("[BackgroundChat] Could not start the next waiting question for session %s", session_id)


# ---------------------------------------------------------------------------
# Jira follow-up helpers
# ---------------------------------------------------------------------------

_JIRA_TOOL_NAMES = frozenset(('jira_add_comment', 'jira_create_issue'))


# A look for the Monitoring page is given an investigation's context to read
# with. It is not an incident's investigation, so it has no findings to file.
_MONITORING_SOURCES = frozenset({'monitor_request', 'monitor_question', 'monitor_checks', 'auto_monitors'})


def _should_file_in_jira(rca_context: Optional[Dict[str, Any]], session_id: str, user_id: str) -> bool:
    """Whether the post-investigation Jira filing step should run."""
    if not (rca_context and rca_context.get('integrations', {}).get('jira')):
        return False
    if rca_context.get('source') in _MONITORING_SOURCES:
        return False
    # A question by text is read-only: nothing is filed for it.
    if rca_context.get('source') == 'text':
        return False
    # Connected Jira is a context source until the org turns comment-back on.
    from routes.jira.jira_routes import jira_comment_back_enabled
    if not jira_comment_back_enabled(user_id):
        return False
    return not _session_has_successful_jira_action(session_id, user_id=user_id)


def _session_has_successful_jira_action(session_id: str, user_id: str) -> bool:
    """Return True if the session already contains a successful Jira tool call.

    Used after _run_jira_action to confirm the agent actually filed.
    """
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:JiraActionCheck]")
                cursor.execute(
                    "SELECT messages FROM chat_sessions WHERE id = %s", (session_id,)
                )
                row = cursor.fetchone()
                if not row or not row[0]:
                    return False
                msgs = row[0] if isinstance(row[0], list) else json.loads(row[0])
                return _any_jira_success(msgs)
    except Exception as exc:
        logger.warning(f"[JiraFollowup] Failed to check existing actions: {exc}")
    return False


def _any_jira_success(msgs: list) -> bool:
    """Scan chat messages for a successful Jira tool call."""
    for msg in msgs:
        for tc in (msg.get('toolCalls') or []):
            if (tc.get('tool_name') or '').lower() not in _JIRA_TOOL_NAMES:
                continue
            if _tool_call_succeeded(tc):
                return True
    return False


def _tool_call_succeeded(tc: dict) -> bool:
    """Return True if a single tool-call dict indicates success."""
    output = tc.get('output') or ''
    try:
        parsed = json.loads(output) if isinstance(output, str) else output
        if isinstance(parsed, dict) and parsed.get('status') == 'success':
            return True
    except (json.JSONDecodeError, TypeError, ValueError):
        if '"success"' in str(output):
            return True
    return False


def _build_jira_followup_prompt(jira_mode: str, service_name: str = "") -> str:
    """Return the prompt for the Jira filing step after investigation completes."""
    comment_format = (
        "\n\nFormat the comment using markdown — it will be rendered as rich text in Jira.\n"
        "Use this structure:\n\n"
        "## Aurora RCA — {Short Title}\n\n"
        "### Root Cause\n"
        "{1-2 sentences. Be specific about the failure mechanism.}\n\n"
        "### Impact\n"
        "{1 sentence. Service, duration, user-facing effect.}\n\n"
        "### Evidence\n"
        "- {Key data point 1 with specific numbers/timestamps}\n"
        "- {Key data point 2}\n\n"
        "### Remediation\n"
        "1. **Immediate**: {What to do right now}\n"
        "2. **Follow-up**: {Prevent recurrence}\n\n"
        "RULES:\n"
        "- Keep it concise (15-25 lines max)\n"
        "- Use **bold** for emphasis on key terms\n"
        "- Use `code` for service names, commands, config values\n"
        "- Use bullet lists for evidence, numbered lists for remediation steps\n"
        "- No investigation logs, no 'I analyzed...', third person factual tone\n"
        "- Include specific numbers, timestamps, and metric values\n\n"
        "After the tool call succeeds, it returns a `url` field. "
        "Include this link in your response as a markdown link: [View in Jira](URL)"
    )

    issue_format = (
        "\n\nFormat the issue description using markdown — it will be rendered as rich text in Jira.\n"
        "Use this structure:\n\n"
        "## Summary\n"
        "{2-3 sentence overview of the incident.}\n\n"
        "## Root Cause\n"
        "{Detailed explanation of what went wrong and why.}\n\n"
        "## Impact\n"
        "- **Service**: {affected service(s)}\n"
        "- **Duration**: {how long}\n"
        "- **Severity**: {critical/high/medium/low}\n"
        "- **User-facing**: {yes/no and what users saw}\n\n"
        "## Evidence\n"
        "- {Key finding 1 with specific data}\n"
        "- {Key finding 2}\n"
        "- {Key finding 3}\n\n"
        "## Remediation\n"
        "### Immediate\n"
        "1. {Step 1}\n"
        "2. {Step 2}\n\n"
        "### Long-term\n"
        "1. {Preventive measure 1}\n"
        "2. {Preventive measure 2}\n\n"
        "RULES:\n"
        "- Use **bold** for key terms, `code` for service names/commands\n"
        "- Use bullet lists for evidence, numbered lists for action items\n"
        "- No investigation logs, third person factual tone\n"
        "- Include specific numbers, timestamps, metric values\n\n"
        "For the summary field, use: 'Incident: {service} — {short description}'\n\n"
        "After the tool call succeeds, it returns a `url` field. "
        "Include this link in your response as a markdown link: [View in Jira](URL)"
    )

    svc = service_name.replace("\\", "\\\\").replace('"', '\\"') if service_name else ""

    base = (
        "Your investigation is complete. Now file your findings in Jira.\n\n"
        "IMPORTANT: Use the project key from issues you already found earlier "
        "in this conversation. Do NOT guess project keys like 'OPS' or 'PROJECT' "
        "— use the real key you saw in search results.\n\n"
        "1. Search for an existing Jira issue related to this incident:\n"
    )
    if svc:
        base += (
            f"   jira_search_issues(jql='text ~ \"{svc}\" AND type in "
            "(Bug, Incident) ORDER BY updated DESC')\n"
        )
    else:
        base += (
            "   jira_search_issues(jql='text ~ \"<service_name>\" AND type in "
            "(Bug, Incident) ORDER BY updated DESC')\n"
        )
    if jira_mode == "comment_only":
        return (
            base
            + "2. Add your RCA findings as a single comment on the most relevant issue "
            "using jira_add_comment.\n\n"
            "You are in COMMENT ONLY mode. Do NOT create new issues.\n"
            "File EXACTLY ONE comment. Never more.\n\n"
            "Execute the tool calls now — do not just describe what you would do."
            + comment_format
        )
    return (
        base
        + "2. If a matching issue is found:\n"
        "   - Add your RCA findings as a single comment using jira_add_comment.\n"
        "   - Do NOT create a new issue.\n"
        "3. If NO matching issue is found:\n"
        "   - Create one using jira_create_issue with:\n"
        "     project_key from the search results, "
        f"summary like 'Incident: {svc or '<service_name>'} — brief description', issue_type='Bug'.\n"
        "   - Put the full RCA findings in the description field.\n"
        "   - Do NOT add a separate comment — the description is enough.\n\n"
        "File EXACTLY ONE Jira action (one comment OR one issue). Never both.\n\n"
        "Execute the tool calls now — do not just describe what you would do."
        + issue_format
    )


def _snapshot_session_messages(session_id: str, user_id: str) -> list:
    """Return the current UI messages list for the session."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:SnapshotMessages]")
                cursor.execute(
                    "SELECT messages FROM chat_sessions WHERE id = %s", (session_id,)
                )
                row = cursor.fetchone()
                if row and row[0]:
                    return row[0] if isinstance(row[0], list) else json.loads(row[0])
    except Exception as exc:
        logger.error(f"[JiraFollowup] Failed to snapshot messages: {exc}")
    return []


def _merge_investigation_messages(session_id: str, investigation_messages: list, followup_prompt_prefix: str = "", user_id: str = "") -> None:
    """Replace session messages with investigation + Jira-only follow-up messages.
    
    The Jira follow-up workflow saves compressed investigation context + Jira
    messages to the session. We need the full investigation messages followed by
    only the new Jira-specific messages (to avoid duplicating the compressed
    context that the workflow injected).
    """
    if not investigation_messages:
        return
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:MergeMessages]")
                cursor.execute(
                    "SELECT messages FROM chat_sessions WHERE id = %s", (session_id,)
                )
                row = cursor.fetchone()
                followup = (row[0] if isinstance(row[0], list) else json.loads(row[0])) \
                    if row and row[0] else []

                # Find where the Jira-specific messages start by looking for the
                # follow-up prompt. Everything before it is re-injected context
                # that duplicates the investigation.
                jira_start_idx = -1
                if followup_prompt_prefix:
                    for i, msg in enumerate(followup):
                        text = msg.get('text') or msg.get('content') or ''
                        if msg.get('sender') == 'user' and text.startswith(followup_prompt_prefix[:80]):
                            jira_start_idx = i
                            break

                # If we can't find the follow-up user message, Phase 2 produced
                # no new messages (e.g. guardrail blocked it). Returning the
                # entire `followup` here would duplicate the investigation,
                # since `investigation_messages` already contains those rows.
                jira_only = followup[jira_start_idx:] if jira_start_idx >= 0 else []
                merged = investigation_messages + jira_only
                cursor.execute(
                    "UPDATE chat_sessions SET messages = %s::jsonb WHERE id = %s",
                    (json.dumps(merged), session_id),
                )
                conn.commit()
        logger.info(
            f"[JiraFollowup] Merged messages: {len(investigation_messages)} investigation "
            f"+ {len(jira_only)} jira-only (skipped {len(followup) - len(jira_only)} context duplicates) "
            f"= {len(merged)} total"
        )
    except Exception as exc:
        logger.error(f"[JiraFollowup] Failed to merge messages: {exc}")


async def _run_jira_action(
    *,
    session_id: str,
    user_id: str,
    incident_id: Optional[str],
    incident_start_time: Optional[str],
    provider_preference: Optional[List[str]],
    rca_context: dict,
    mode: str,
    wf,
    background_ws,
) -> None:
    """Run the Jira filing step after the RCA investigation completes.

    This is a deterministic second phase: investigate first, then file.
    """
    from chat.backend.agent.utils.state import State
    from chat.backend.agent.llm import ModelConfig
    from main_chatbot import process_workflow_async

    from utils.auth.stateless_auth import get_user_preference

    jira_mode = get_user_preference(user_id, "jira_mode", default="comment_only") or "comment_only"

    service_name = ""
    if incident_id:
        try:
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cur:
                    set_rls_context(cur, conn, user_id, log_prefix="[JiraAction]")
                    cur.execute("SELECT alert_service FROM incidents WHERE id = %s", (incident_id,))
                    row = cur.fetchone()
                    if row and row[0]:
                        service_name = row[0]
        except Exception as exc:
            logger.debug("[JiraAction] Could not look up service name: %s", exc)

    followup_text = _build_jira_followup_prompt(jira_mode, service_name=service_name)

    investigation_messages = _snapshot_session_messages(session_id, user_id=user_id)
    logger.info(f"[JiraAction] Saved {len(investigation_messages)} investigation messages")

    # Flush any pending async context save so the Jira follow-up can load
    # the full investigation history from the DB.
    try:
        from chat.backend.agent.utils.persistence.context_manager import ContextManager
        await ContextManager.flush_session(session_id)
    except Exception as exc:
        logger.warning(f"[JiraAction] Failed to flush context for {session_id}: {exc}")

    followup_state = State(
        user_id=user_id,
        session_id=session_id,
        incident_id=incident_id,
        incident_start_time=incident_start_time,
        provider_preference=provider_preference,
        selected_project_id=None,
        messages=[HumanMessage(content=followup_text)],
        question=followup_text,
        model=ModelConfig.RCA_MODEL,
        mode=mode,
        is_background=True,
        rca_context=rca_context,
    )
    logger.info(f"[JiraAction] Starting Jira step for {session_id} (jira_mode={jira_mode})")

    try:
        await process_workflow_async(wf, followup_state, background_ws, user_id, incident_id=incident_id)
        if hasattr(wf, '_wait_for_ongoing_tool_calls'):
            await wf._wait_for_ongoing_tool_calls()
    except Exception as exc:
        logger.error(f"[JiraAction] Failed: {exc}")
        _merge_investigation_messages(session_id, investigation_messages,
                                       followup_prompt_prefix=followup_text[:80], user_id=user_id)
        return

    _merge_investigation_messages(session_id, investigation_messages,
                                   followup_prompt_prefix=followup_text[:80], user_id=user_id)
    logger.info(f"[JiraAction] Completed for {session_id}")


async def _write_monitor_checks(
    *,
    session_id: str,
    user_id: str,
    action_id: Optional[str],
    provider_preference: Optional[List[str]],
    rail_text: str,
    wf,
    background_ws,
) -> None:
    """A monitor's run ended with its verdict recorded: have it write its checks. Never raises.

    One more step of the same conversation, on the main model, for a monitor whose study has
    no checks yet (services/actions/monitor_checks.py). The run has just looked at everything,
    so it does not look again. Only this step is given save_monitor_checks.
    """
    from chat.backend.agent.llm import ModelConfig
    from chat.backend.agent.tools.cloud_tools import set_user_context
    from chat.backend.agent.utils.state import State
    from main_chatbot import process_workflow_async
    from services.actions import monitor_checks

    step = monitor_checks.after_monitor_run(user_id, action_id)
    if not step:
        return
    prompt, meta = step
    before = _snapshot_session_messages(session_id, user_id=user_id)
    try:
        # So the step loads the whole run from the database.
        from chat.backend.agent.utils.persistence.context_manager import ContextManager
        await ContextManager.flush_session(session_id)
        state = State(
            user_id=user_id,
            session_id=session_id,
            provider_preference=provider_preference,
            selected_project_id=None,
            messages=[HumanMessage(content=prompt)],
            # The only part a person wrote: what the input rail should look at.
            question=rail_text,
            model=ModelConfig.MAIN_MODEL,
            mode=monitor_checks.MONITOR_MODE,
            is_background=True,
            rca_context=_build_rca_context(user_id=user_id, trigger_metadata=meta,
                                           provider_preference=provider_preference),
            trigger_source=monitor_checks.SOURCE,
            trigger_metadata=meta,
            permitted_tools=_resolve_permitted_tools(user_id),
        )
        set_user_context(user_id=user_id, session_id=session_id, provider_preference=provider_preference,
                         selected_project_id=None, mode=monitor_checks.MONITOR_MODE, state=state, workflow=wf)
        succeeded = await process_workflow_async(wf, state, background_ws, user_id, incident_id=None)
        if hasattr(wf, '_wait_for_ongoing_tool_calls'):
            await wf._wait_for_ongoing_tool_calls()
        failed = wf._get_state_attr(wf._last_state, "agent_error") if wf._last_state else None
        if succeeded and not failed and not was_guardrail_blocked(wf, state):
            # A step that saved nothing leaves its monitor on its schedule only. One that
            # stopped on an error keeps its row, so a later run is given the step again.
            monitor_checks.writer_finished(user_id, action_id, meta["study_mark"])
    except Exception:
        logger.exception("[BackgroundChat] The step that writes a monitor's checks failed")
    finally:
        # The step saves the run again in a shortened form: put the run's own messages back, then the step's.
        _merge_investigation_messages(session_id, before, followup_prompt_prefix=prompt[:80], user_id=user_id)
        _update_session_status(session_id, "completed", user_id=user_id)


def _action_has_system_key(action_id: Optional[str], system_key: str,
                           user_id: Optional[str] = None) -> bool:
    """Whether action_id is the built-in system action with this system_key.

    Used to scope a write tool to the one action that should have it, rather than
    to every background run. Fails closed: an unknown action_id or a failed lookup
    returns False, so the tool is withheld rather than handed out by accident.
    """
    if not action_id:
        return False
    try:
        with db_pool.get_connection() as conn:
            with conn.cursor() as cur:
                set_rls_context(cur, conn, user_id, log_prefix="[BackgroundChat:SystemKeyCheck]")
                cur.execute(
                    "SELECT 1 FROM actions WHERE id = %s AND system_key = %s",
                    (action_id, system_key),
                )
                return cur.fetchone() is not None
    except Exception as e:
        logger.warning("[BackgroundChat] _action_has_system_key(%s) lookup failed: %s", system_key, e)
        return False


def _action_is_generate_postmortem(action_id: Optional[str], user_id: Optional[str] = None) -> bool:
    """Return True when action_id belongs to the built-in 'generate_postmortem' system action."""
    return _action_has_system_key(action_id, "generate_postmortem", user_id)


async def _execute_background_chat(
    user_id: str,
    session_id: str,
    initial_message: str,
    trigger_metadata: Optional[Dict[str, Any]] = None,
    provider_preference: Optional[List[str]] = None,
    incident_id: Optional[str] = None,
    mode: str = "ask",
    rail_text: Optional[str] = None,
    send_notifications: bool = True,
) -> Dict[str, Any]:
    """Execute the background chat workflow asynchronously.

    This function mirrors the workflow setup in main_chatbot.py but:
    - Uses BackgroundWebSocket instead of a real WebSocket
    - Uses the specified mode ("ask" for read-only, "agent" for execution)
    - Sets is_background=True to skip confirmations
    """
    # Import here to avoid circular dependencies
    from chat.backend.agent.agent import Agent
    from chat.backend.agent.db import PostgreSQLClient
    from chat.backend.agent.utils.state import State
    from chat.backend.agent.workflow import Workflow
    from chat.backend.agent.tools.cloud_tools import set_user_context
    from chat.background.background_websocket import BackgroundWebSocket
    from main_chatbot import process_workflow_async
    
    try:
        
        # Reuse a per-worker Agent to avoid recreating PostgreSQLClient
        # and LLMManager on every task (~2s cold-start savings).
        agent = _get_worker_agent()
        
        # Create workflow for this session
        wf = Workflow(agent, session_id)
        logger.info("[BackgroundChat] Created agent + workflow (singleton reuse)")

        # Slack mentions leave a "Thinking…" placeholder; keep editing it with live
        # progress so a long investigation doesn't look hung. Other sources get the
        # plain discarding websocket.
        progress_reporter = _build_slack_progress_reporter(user_id, trigger_metadata, wf)
        background_ws = BackgroundWebSocket(
            on_message=progress_reporter.observe if progress_reporter else None
        )
        
        # Build RCA context for system prompt (NOT added to user message)
        rca_context = _build_rca_context(
            user_id=user_id,
            trigger_metadata=trigger_metadata,
            provider_preference=provider_preference,
        )
        if rca_context:
            logger.info(f"[BackgroundChat] Built RCA context: source={rca_context.get('source')}, providers={rca_context.get('providers')}")

        # Create the initial message; tag it so the UI layer can skip the
        # synthesized RCA scaffold (internal instructions, not user input).
        # Slack/Google Chat messages are user-authored and should NOT be hidden.
        # Action prompts should also be visible to the user in the chat UI.
        source = trigger_metadata.get("source", "") if trigger_metadata else ""
        is_scaffold = source in _RCA_SOURCES and source not in ('slack', 'teams', 'google_chat', 'chat', 'action', 'text', 'monitor_request', 'monitor_question', 'auto_monitors')
        human_message = HumanMessage(
            content=initial_message,
            additional_kwargs={"is_rca_scaffold": is_scaffold},
        )

        # Import centralized model config
        from chat.backend.agent.llm import ModelConfig

        # state.question is what input guardrails evaluate (see
        # workflow._get_input_rail_text). For synthesized RCA prompts built
        # around an external webhook payload, only the webhook-authored text
        # should be rail-checked — the internal instruction scaffolding is not
        # user input and would produce false positives. Callers pass rail_text
        # for that case; fall back to initial_message to preserve legacy
        # semantics for triggers that forward a raw user question.
        rail_question = rail_text if rail_text is not None else initial_message

        # State.incident_id is read-only context for downstream nodes (triage
        # uses it to look up prior findings, prompt_builder for RCA scaffolding).
        # Distinct from the function param `incident_id` which gates RCA-style
        # side effects — incident-chat follow-ups pass that as None but still
        # need the incident in state so context-aware nodes can find it.
        context_incident_id = incident_id or (trigger_metadata or {}).get("incident_id")

        # Fetch the real incident start time so downstream agents never have to
        # infer or guess it from alert text (which causes date hallucinations).
        incident_start_time: Optional[str] = None
        if context_incident_id:
            try:
                with db_pool.get_admin_connection() as _conn:
                    with _conn.cursor() as _cur:
                        set_rls_context(_cur, _conn, user_id, log_prefix="[BackgroundChat:StartTime]")
                        _cur.execute(
                            "SELECT started_at FROM incidents WHERE id = %s",
                            (context_incident_id,),
                        )
                        row = _cur.fetchone()
                        if row and row[0]:
                            started_at = row[0]
                            if started_at.tzinfo is None:
                                started_at = started_at.replace(tzinfo=timezone.utc)
                            incident_start_time = started_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception as _e:
                logger.warning(f"[BackgroundChat] Could not fetch incident started_at: {_e}")
        logger.info("[BackgroundChat] incident_start_time=%r for incident %s", incident_start_time, context_incident_id)

        # True when triggered by the "Generate Postmortem" action; gates save_postmortem.
        # source is "postmortem_generation" when no action_id exists, "action" otherwise.
        _tm_source = (trigger_metadata or {}).get("source", "")
        _is_postmortem_action = _tm_source == "postmortem_generation" or (
            _tm_source == "action"
            and _action_is_generate_postmortem((trigger_metadata or {}).get("action_id"), user_id)
        )

        # True only for the built-in right-sizing action; gates the Slack card
        # write tool so an ordinary chat cannot post a recommendation card.
        _is_hpa_vpa_action = _tm_source == "action" and _action_has_system_key(
            (trigger_metadata or {}).get("action_id"), "hpa_vpa_rightsizing", user_id
        )

        # True only for the built-in coverage scan; lets its checks for unwatched
        # assets open cases from the start (detection_check_tool._starts_active).
        _is_coverage_scan_action = _tm_source == "action" and _action_has_system_key(
            (trigger_metadata or {}).get("action_id"), "monitoring_coverage_scan", user_id
        )

        # True only for a monitor a person asked for on the Monitoring page
        # (services/detection/requests.py). A background run has nobody in it,
        # but this one was started by a person's own request, so the check it
        # saves is theirs (detection_check_tool._asked_by_a_person).
        _is_monitor_request = _tm_source == "monitor_request"

        # Create state with is_background=True and rca_context for system prompt
        # Use centralized model configuration for RCA with provider mode awareness
        _is_pr_review = _tm_source == "change_gating"

        state = State(
            user_id=user_id,
            # Resolved while the account still says it: a step that runs after
            # the owner is removed files its findings under this organization.
            # Read from the account, not a worker's cached answer: someone who
            # has just joined another organization runs in that one.
            org_id=get_org_id_for_user(user_id, fresh=True),
            session_id=session_id,
            incident_id=context_incident_id,
            incident_start_time=incident_start_time,
            provider_preference=provider_preference,
            selected_project_id=None,
            messages=[human_message],
            question=rail_question,
            # A monitor a person asked for gets the strongest model; see monitor_model().
            model=(ModelConfig.monitor_model()
                   if _is_monitor_request or _tm_source == "monitor_question"
                   # A monitor's first run, the study, the writer of its checks, and the run
                   # a check's fixer asked for are done on the main model.
                   else ModelConfig.MAIN_MODEL
                   if (_tm_source == "action" and ((trigger_metadata or {}).get("monitor_study") is True
                                                   or (trigger_metadata or {}).get("monitor_second_look") is True))
                   or _tm_source == "monitor_checks"
                   # A monitor Action run (MONITORING_VERSION=actions); see _monitor_model_for_run().
                   else _monitor_model_for_run()
                   if _tm_source == "action" and (trigger_metadata or {}).get("monitor") is True
                   else ModelConfig.RCA_MODEL),
            mode=mode,
            is_background=True,
            is_postmortem_action=_is_postmortem_action,
            is_hpa_vpa_action=_is_hpa_vpa_action,
            is_coverage_scan_action=_is_coverage_scan_action,
            is_monitor_request=_is_monitor_request,
            is_pr_review=_is_pr_review,
            rca_context=rca_context,
            trigger_source=_tm_source or None,
            trigger_metadata=dict(trigger_metadata) if trigger_metadata else None,
            permitted_tools=_resolve_permitted_tools(user_id),
        )
        logger.info(
            f"[BackgroundChat] Created state with is_background=True, is_postmortem_action={_is_postmortem_action}, "
            f"mode={mode}, model={state.model}, rca_context={'set' if rca_context else 'None'}, context_incident_id={context_incident_id}"
        )
        
        # Set user context for tools (AFTER state is created so we can pass it)
        set_user_context(
            user_id=user_id,
            session_id=session_id,
            provider_preference=provider_preference,
            selected_project_id=None,
            mode=mode,
            state=state,  # Pass state so incident_id is available in context
            workflow=wf,  # Pass workflow so RCA context updates can be injected
        )
        logger.info(f"[BackgroundChat] Set user context with mode={mode}, incident_id={incident_id}")

        # Set UI state (preserve triggerMetadata so it persists when workflow saves)
        wf._ui_state = {
            "selectedMode": "ask" if mode == waiting_yes.MODE else mode,
            "selectedProviders": provider_preference or [],
            "isBackground": True,
        }
        if trigger_metadata:
            wf._trigger_metadata = trigger_metadata
            wf._ui_state["triggerMetadata"] = trigger_metadata

        # Determine early so it can gate the incident_id passed to process_workflow_async.
        is_action_source = (trigger_metadata or {}).get('source') == 'action'

        # Run the workflow - this is the same function used by regular chats
        progress_task = asyncio.create_task(progress_reporter.run()) if progress_reporter else None
        try:
            if mode == waiting_yes.MODE:
                # Beside their message, never in it: the chat finds their saved message by its words.
                ran = await asyncio.to_thread(waiting_yes.run, user_id, session_id, initial_message)
                if ran:
                    state.messages.insert(0, SystemMessage(content=ran))
            succeeded = await process_workflow_async(
                wf, state, background_ws, user_id, incident_id=None if is_action_source else incident_id,
            )
            if (trigger_metadata or {}).get("alert_delivery"):
                if not succeeded:
                    raise RuntimeError("Alert investigation workflow did not complete")
                if was_guardrail_blocked(wf, state):
                    raise RuntimeError("Alert investigation was blocked by the input guardrail")

            # CRITICAL: Wait for any ongoing tool calls to complete before marking as done
            # The workflow stream might complete, but tool calls could still be running
            if hasattr(wf, '_wait_for_ongoing_tool_calls'):
                await wf._wait_for_ongoing_tool_calls()
        finally:
            # Must finish before the final answer is written to the same Slack
            # message, or a late progress edit would overwrite the real response.
            if progress_reporter and progress_task:
                progress_reporter.stop()
                try:
                    await progress_task
                except Exception:
                    logger.debug("[BackgroundChat] Slack progress task ended with error", exc_info=True)
                logger.info("[BackgroundChat] Slack progress updates sent: %d", progress_reporter.updates_sent)

        # The agent turns a model error it could not recover from into a chat
        # reply. For the incident's RCA that is not a finished investigation:
        # raise, so it ends with a partial report like any other early stop.
        _agent_error = wf._get_state_attr(wf._last_state, "agent_error") if wf._last_state else None
        if (_agent_error and incident_id and not is_action_source
                and (send_notifications or is_continuation(trigger_metadata))):
            raise RuntimeError(f"The investigation agent stopped on an error: {_agent_error}")
        # A continuation the input rail stopped never ran: the investigation is
        # still unfinished, and its earlier report stands.
        if incident_id and is_continuation(trigger_metadata) and was_guardrail_blocked(wf, state):
            raise ContinuationBlocked("The continuation was blocked by the input guardrail")

        guardrail_blocked = was_guardrail_blocked(wf, state)

        # Send Slack response immediately — don't wait for post-processing.
        # Not for a blocked turn, a run that did not finish or one that saved no
        # answer: in a session that is carried on, the newest bot message is then
        # the answer to an earlier question. The block reply, or the error, is
        # posted further down.
        _slack_early_sent = False
        from_slack = bool(trigger_metadata) and trigger_metadata.get('source') in ['slack', 'slack_button']
        answer_saved = None
        from_text = bool(trigger_metadata) and trigger_metadata.get('source') == 'text'
        if (from_slack or from_text) and succeeded and not guardrail_blocked:
            # The model's own error is saved as the reply: no text to a person.
            # Otherwise a text's sender looks for this turn's answer itself, and is tried twice.
            answer_saved = not _agent_error if from_text else _answer_saved_this_turn(user_id, session_id)
        if answer_saved:
            try:
                send = _send_response_to_text if from_text else _send_response_to_slack
                _slack_early_sent = send(user_id, session_id, trigger_metadata)
                if from_text and _slack_early_sent:
                    from utils.notifications import text_turns
                    text_turns.answered(session_id, trigger_metadata.get("turn"))
            except Exception:
                logger.exception("[BackgroundChat] Failed early Slack send")

        # --- Phase 2: Jira action ---
        # Investigation is done. File in Jira only if the org opted in.
        if _should_file_in_jira(rca_context, session_id, user_id):
            await _run_jira_action(
                session_id=session_id,
                user_id=user_id,
                incident_id=incident_id,
                incident_start_time=incident_start_time,
                provider_preference=provider_preference,
                rca_context=rca_context,
                mode=mode,
                wf=wf,
                background_ws=background_ws,
            )
        
        if incident_id:
            # Check if status was already set to complete (shouldn't happen, but log if it does)
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cursor:
                    set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:StatusCheck]")
                    cursor.execute("SELECT aurora_status FROM incidents WHERE id = %s", (incident_id,))
                    row = cursor.fetchone()
                    if row and row[0] == 'complete':
                        logger.error(f"[BackgroundChat] ⚠️ WARNING: Incident {incident_id} aurora_status is already 'complete' before we set it! This indicates a race condition.")
        
        logger.info(f"[BackgroundChat] Workflow execution completed - all streams and tool calls finished")

        # Mark session as completed in DB NOW, before asyncio.run() tears down
        # the event loop (which can kill the process via MCP subprocess cleanup).
        # The finally block only marks failed WHERE status='in_progress', so this
        # protects against the worker dying during event loop shutdown.
        _update_session_status(session_id, "completed", user_id=user_id)

        # Also finalize the incident and enqueue post-RCA tasks here (inside the
        # async function) because asyncio.run() may never return to the caller.
        owns_rca = send_notifications or is_continuation(trigger_metadata)
        is_question = (trigger_metadata or {}).get('source') == SLACK_QUESTION_SOURCE
        # A question that was answered rewrites the report of a finished RCA, and
        # leaves any other incident alone.
        answered = bool(answer_saved) and not _agent_error
        if incident_id and not is_action_source and (
                not is_question or (answered and _rca_is_complete(incident_id, user_id))):
            try:
                with db_pool.get_admin_connection() as conn:
                    with conn.cursor() as cursor:
                        set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:Finalize]")
                        if owns_rca:
                            # The RCA finished. The unfinished reason stays until its
                            # full report is written, so a failed summary keeps the
                            # earlier report continuable.
                            cursor.execute(
                                "UPDATE incidents SET rca_celery_task_id = NULL, rca_run_task_id = NULL "
                                "WHERE id = %s",
                                (incident_id,)
                            )
                        else:
                            cursor.execute(
                                "UPDATE incidents SET rca_celery_task_id = NULL WHERE id = %s",
                                (incident_id,)
                            )
                        conn.commit()
            except Exception as e:
                logger.warning(f"[BackgroundChat] Failed to clear task ID: {e}")

            _update_incident_status_and_aurora(incident_id, "analyzed", "summarizing", user_id=user_id)

            try:
                from chat.background.summarization import generate_incident_summary_from_chat
                generate_incident_summary_from_chat.delay(
                    incident_id=incident_id,
                    user_id=user_id,
                    session_id=session_id,
                    # A continuation's report replaces the card of the run it continued.
                    announce_completion=owns_rca,
                    # The chat keeps only its last turns: the evidence of the RCA a
                    # question follows is in the tool calls recorded as it ran.
                    include_recorded_steps=is_question or is_continuation(trigger_metadata),
                    finishes_rca=owns_rca,
                    **_connector_limit(trigger_metadata),
                )
            except Exception as e:
                logger.exception("[BackgroundChat] Failed to enqueue post-RCA summarization")
                _update_incident_aurora_status(incident_id, "complete", user_id=user_id)

            # Durable learnings from this RCA are saved to org memory by the workflow,
            # which queues the memory collector when it stores the finished
            # conversation. Queueing it here as well ran two collectors side by
            # side on one conversation, so this is only for a run that stopped
            # before that point (a timeout).
            if not succeeded:
                try:
                    from services.memory.collector import extract_memories_from_session
                    extract_memories_from_session.delay(
                        session_id=session_id,
                        user_id=user_id,
                        access_as=(trigger_metadata or {}).get("access_as"),
                    )
                except Exception:
                    logger.debug("[BackgroundChat] Memory save enqueue failed")

        # Fallback: rebuild llm_context_history from UI messages if the save was lost.
        llm_context = _ensure_llm_context_history(session_id, user_id)
        tool_calls = _extract_tool_calls_for_viz(session_id, user_id, llm_context)
        logger.info(f"[BackgroundChat] Extracted {len(tool_calls)} tool calls for visualization")

        # Mark action run as success INSIDE the async function. asyncio.run() may
        # never return to the caller (worker process exits during event loop teardown
        # due to MCP subprocess cleanup), so this must happen before we return.
        if guardrail_blocked:
            # Streaming copies are stripped at end of workflow; persist a real bot
            # message so Slack/Google Chat can replace the "Thinking..." placeholder.
            source = (trigger_metadata or {}).get("source", "")
            block_text = (
                _ACTION_GUARDRAIL_USER_MSG
                if source == "action"
                else _GUARDRAIL_USER_MSG
            )
            _append_block_message(session_id, user_id, block_text)

        action_notification_sent = False
        action_status = None
        if trigger_metadata and trigger_metadata.get('source') == 'action':
            action_error_msg = None
            try:
                from services.actions.executor import update_action_run_status
                if guardrail_blocked:
                    update_action_run_status(
                        run_id=trigger_metadata['run_id'], status='error',
                        user_id=user_id, error_message=_GUARDRAIL_BLOCKED_MSG,
                    )
                    action_status = 'error'
                    action_error_msg = _GUARDRAIL_BLOCKED_MSG
                else:
                    update_action_run_status(run_id=trigger_metadata['run_id'], status='success', user_id=user_id)
                    action_status = 'success'
            except Exception as e:
                logger.error(f"[BackgroundChat] Failed to update action run status: {e}")

            if action_status == 'success' and trigger_metadata.get('monitor'):
                # A monitor's PROBLEM opens an incident and its OK closes it.
                try:
                    from services.actions.monitor_incidents import after_run
                    after_run(user_id, trigger_metadata.get('action_id'), trigger_metadata['run_id'], session_id)
                except Exception:
                    logger.exception("[BackgroundChat] Could not act on the monitor's verdict")
                # A run its checks started for nothing gives them a strike (never raises).
                from services.actions.monitor_wake import after_run as count_strikes
                count_strikes(user_id, trigger_metadata.get('action_id'), trigger_metadata['run_id'])

            if action_status:
                try:
                    from utils.notifications.dispatcher import notify_action_completed
                    notify_action_completed(user_id, trigger_metadata, session_id, status=action_status, error_message=action_error_msg)
                    action_notification_sent = True
                except Exception as e:
                    logger.warning(f"[BackgroundChat] Failed to send action completed notification: {e}")

        if action_status == 'success' and trigger_metadata.get('monitor'):
            # Last, so its verdict is recorded and sent first: a monitor whose study has no
            # checks yet writes them, as one more step of this conversation.
            await _write_monitor_checks(
                session_id=session_id, user_id=user_id, action_id=trigger_metadata.get('action_id'),
                provider_preference=provider_preference, rail_text=rail_question, wf=wf,
                background_ws=background_ws,
            )

        # Dispatch after_rca actions before returning (same reason as above).
        if incident_id and trigger_metadata and trigger_metadata.get('source') not in ('action', SLACK_QUESTION_SOURCE):
            try:
                from services.actions.executor import dispatch_on_incident_actions
                dispatch_on_incident_actions(user_id, str(incident_id), timing='after_rca')
            except Exception:
                logger.debug("[BackgroundChat] Failed to dispatch after_rca actions")

        return {
            "session_id": session_id,
            "status": "completed",
            "trigger_metadata": trigger_metadata,
            "tool_calls": tool_calls,
            "guardrail_blocked": guardrail_blocked,
            "workflow_succeeded": bool(succeeded),
            "answer_saved": answer_saved,
            "after_rca_dispatched": True,
            "slack_sent_early": _slack_early_sent,
            "action_notification_sent": action_notification_sent,
        }
        
    except Exception as e:
        logger.exception(f"[BackgroundChat] Error during execution: {e}")
        raise
        
    finally:
        # Clean up async save queue to allow asyncio.run() to return
        try:
            from chat.backend.agent.utils.persistence.context_manager import ContextManager
            if hasattr(ContextManager, '_instance') and hasattr(ContextManager._instance, 'async_queue'):
                await ContextManager._instance.async_queue.stop()
        except Exception as e:
            logger.error(f"[BackgroundChat] Failed to stop async save queue - potential resource leak: {e}")


TERMINAL_SESSION_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _append_block_message(session_id: str, user_id: str, text: str, **marks: Any) -> bool:
    """Append a visible bot message to the session so the chat isn't empty.

    True only when the message was saved: the session row existed and the
    write committed. *marks* are stored on the message beside its text.
    """
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat]")
                # Locked, so a turn saved meanwhile isn't overwritten by this rewrite.
                cursor.execute("SELECT messages FROM chat_sessions WHERE id = %s FOR UPDATE", (session_id,))
                row = cursor.fetchone()
                raw = row[0] if row else None
                if isinstance(raw, list):
                    messages = raw
                elif raw:
                    messages = json.loads(raw)
                else:
                    messages = []
                messages.append({**marks, "sender": "bot", "text": text, "message_number": len(messages) + 1})
                cursor.execute(
                    "UPDATE chat_sessions SET messages = %s::jsonb, updated_at = %s WHERE id = %s",
                    (json.dumps(messages), datetime.now(), session_id),
                )
                saved = row is not None and cursor.rowcount == 1
            conn.commit()
        if not saved:
            logger.error("[BackgroundChat] Block message not saved: session %s not found", session_id)
        return saved
    except Exception as e:
        logger.error(f"[BackgroundChat] Failed to append block message: {e}")
        return False


def _update_session_status(session_id: str, status: str, user_id: str) -> None:
    """Update the status of a chat session.
    
    Args:
        session_id: The chat session ID
        status: New status ('in_progress', 'completed', 'failed', 'cancelled', 'active')
        user_id: User ID for RLS context (required from Celery workers)
    """
    rows_updated = 0
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat]"):
                    return
                cursor.execute(
                    "UPDATE chat_sessions SET status = %s, updated_at = %s "
                    "WHERE id = %s AND status != ALL(%s)",
                    (status, datetime.now(), session_id, list(TERMINAL_SESSION_STATUSES))
                )
                rows_updated = cursor.rowcount
                if rows_updated == 0:
                    cursor.execute("SELECT status FROM chat_sessions WHERE id = %s", (session_id,))
                    existing = cursor.fetchone()
                    if existing is None:
                        logger.info(f"[BackgroundChat] No session found with id {session_id}")
                    elif existing[0] in TERMINAL_SESSION_STATUSES:
                        logger.info(
                            f"[BackgroundChat] Skipped update for session {session_id}: "
                            f"already in terminal status '{existing[0]}'"
                        )
                    else:
                        logger.info(
                            f"[BackgroundChat] Update for session {session_id} to '{status}' "
                            f"affected 0 rows (current status='{existing[0]}')"
                        )
                else:
                    logger.info(f"[BackgroundChat] Updated session {session_id} status to '{status}' (rows={rows_updated})")
            conn.commit()
    except Exception as e:
        logger.error(f"[BackgroundChat] Failed to update session {session_id} status to '{status}': {e}")
        return

    if rows_updated > 0 and status in TERMINAL_SESSION_STATUSES:
        _propagate_suggestion_status(session_id, status)
        _save_queued_alerts(user_id, session_id)


def _save_queued_alerts(user_id: str, session_id: str) -> None:
    """Correlated alerts the ended run never read go into its chat, not to waste."""
    try:
        from chat.background.context_updates import save_queued_updates
        save_queued_updates(user_id, session_id)
    except Exception:
        logger.warning("[BackgroundChat] Could not save the alerts queued for session %s", session_id,
                       exc_info=True)


def _answer_for_unstarted_question(user_id: str, session_id: str, trigger_metadata: Dict[str, Any]) -> None:
    """A queued question that will not start is not left on "Thinking…", nor its turn held.

    Usually the sweep has done both. But its chat can also read as failed because
    another run in it failed, or its turn can have been given away while it waited
    for a worker (the incident page's chat does not queue), and then nobody
    answered for it. In Slack the answer is an edit of the question's own
    placeholder, so saying it twice shows once; a text would be sent twice, so
    there only the turn is handed on. Only its own turn is ended.
    """
    if trigger_metadata.get("source") == SLACK_QUESTION_SOURCE:
        try:
            _send_response_to_slack(user_id, session_id, trigger_metadata, force_text=_WORKER_LOST_REPLY)
        except Exception:
            logger.exception("[BackgroundChat] Could not answer for the unstarted question of session %s", session_id)
    try:
        from utils.notifications import text_turns
        text_turns.done(session_id, trigger_metadata.get("turn"))
    except Exception:
        logger.exception("[BackgroundChat] Could not start the next waiting question for session %s", session_id)


def _turn_is_over(session_id: str, user_id: str, turn_id: Optional[str]) -> bool:
    """Whether the sweep has answered for this queued question, so it must not start.

    The sweep takes a session by its row and only then gives the turn away, so
    the turn alone can still read as this run's. The first beat settles it on the
    row: once it lands the sweep no longer takes the session, and when it does
    not land on a session the sweep has failed, the sweep was first.
    """
    if not turn_id:
        return False
    from chat.background.liveness import touch_session
    from utils.notifications import text_turns

    if not text_turns.is_current(session_id, turn_id):
        return True
    try:
        if touch_session(session_id, user_id):
            # Asked again: the sweep may have handed the chat on and the next
            # question reopened it since the first look, and the beat then
            # landed on that question's chat.
            return not text_turns.is_current(session_id, turn_id)
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:Turn]"):
                return False
            cursor.execute("SELECT status, ui_state->'triggerMetadata'->>'turn' FROM chat_sessions WHERE id = %s",
                           (session_id,))
            row = cursor.fetchone()
        # Failed while this run's turn was the one it was reopened for: the sweep
        # answered for this run. Failed with another turn stored, it was never
        # reopened for this one (started by the version before), and it runs.
        return bool(row) and row[0] == "failed" and row[1] == turn_id
    except Exception:
        logger.warning("[BackgroundChat] Could not check the turn of session %s", session_id, exc_info=True)
        return False


def reopen_session(session_id: str, user_id: str, trigger_metadata: Optional[Dict[str, Any]] = None) -> None:
    """A chat that is carried on has a run again, which answers to *trigger_metadata*.

    Its last run left it completed or failed. In progress, the worker's heartbeat
    counts (it only touches a session in progress), the sweep answers for a worker
    that dies, and a continuation of the investigation waits for the answer. The
    old run's last beat is dropped, so this run is not judged on it while queued.
    Where its reply goes is stored with it, not when a worker picks it up: the
    sweep answers for a run that never started, and would answer the question
    before it.

    Raises when the chat could not be reopened, and the run must then not be
    started: found on a chat still marked failed, it would take itself for one
    the sweep has answered for (_turn_is_over).
    """
    target = None
    if trigger_metadata and trigger_metadata.get("source") in _CHAT_REPLY_SOURCES:
        target = json.dumps(trigger_metadata, default=str)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:Reopen]"):
            raise RuntimeError(f"No organization for the owner of session {session_id}")
        # In one statement: a chat reopened without its new reply target would
        # have the sweep answer the question before.
        cursor.execute(_REOPEN_SQL, (target, target, session_id))
        conn.commit()


def _propagate_suggestion_status(session_id: str, status: str) -> None:
    """Propagate a terminal session status to any linked incident_suggestions rows.

    This ensures suggestions whose execution was kicked off via *session_id*
    get their ``execution_status`` moved out of ``in_progress`` (or ``executed``)
    when the session finishes or is cleaned up.
    """
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                # No RLS needed — incident_suggestions not RLS-protected
                cursor.execute(
                    """UPDATE incident_suggestions
                       SET execution_status = %s
                       WHERE execution_session_id = %s::uuid
                         AND execution_status IN ('in_progress', 'executed')""",
                    (status, session_id),
                )
                if cursor.rowcount > 0:
                    conn.commit()
                    logger.info(f"[BackgroundChat] Updated suggestion execution_status to '{status}' for session {session_id}")
    except Exception as e:
        logger.warning(f"[BackgroundChat] Failed to update suggestion execution_status for session {session_id}: {e}")


def _update_incident_aurora_status(incident_id: str, aurora_status: str, user_id: str) -> None:
    """Update incident aurora_status (running/complete/error).

    Args:
        incident_id: The incident ID
        aurora_status: New status ('running', 'complete', 'error', 'summarizing')
        user_id: The user ID for RLS context and lifecycle event recording
    """
    # Map aurora_status values to lifecycle event types
    _STATUS_EVENT_MAP = {
        'running': 'rca_started',
        'complete': 'rca_completed',
        'error': 'rca_error',
    }
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                resolved_org_id = set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:AuroraStatus]")
                if not resolved_org_id:
                    return
                now = datetime.now()
                if aurora_status == 'complete':
                    cursor.execute(
                        """UPDATE incidents
                           SET aurora_status = %s, updated_at = %s,
                               analyzed_at = COALESCE(analyzed_at, %s)
                           WHERE id = %s""",
                        (aurora_status, now, now, incident_id)
                    )
                else:
                    cursor.execute(
                        "UPDATE incidents SET aurora_status = %s, updated_at = %s WHERE id = %s",
                        (aurora_status, now, incident_id)
                    )
            conn.commit()
            logger.info(f"[BackgroundChat] Set incident {incident_id} aurora_status to '{aurora_status}'")

            # Record lifecycle event for trackable status transitions
            event_type = _STATUS_EVENT_MAP.get(aurora_status)
            if event_type and user_id:
                try:
                    # RLS already set on this conn above
                    with conn.cursor() as cursor:
                        cursor.execute(
                            """INSERT INTO incident_lifecycle_events
                               (incident_id, user_id, org_id, event_type, new_value)
                               VALUES (%s, %s, %s, %s, %s)""",
                            (incident_id, user_id, resolved_org_id, event_type, aurora_status)
                        )
                    conn.commit()
                    logger.info(f"[BackgroundChat] Recorded lifecycle event '{event_type}' for incident {incident_id}")
                except Exception as le:
                    logger.error(f"[BackgroundChat] Failed to record lifecycle event '{event_type}' for incident {incident_id}: {le}")
    except Exception as e:
        logger.error(f"[BackgroundChat] Failed to update aurora_status: {e}")


# How an RCA that stopped early was handled (see _summarize_unfinished_investigation).
REPORTED = "reported"  # its partial report is being written, or it already finished
UNSUMMARIZED = "unsummarized"  # nothing to report: the caller fails it as before


def _summarize_unfinished_investigation(
    incident_id: str, user_id: str, session_id: str, reason: str, run_task_id: Optional[str] = None,
) -> str:
    """Send an RCA that was stopped early to the summary, marked incomplete.

    Used when the time limit, the stall watchdog or an error ends the RCA, or
    the sweep finds its worker dead: the evidence it gathered becomes a partial
    report instead of a bare failure.

    The run claims the RCA by clearing ``rca_run_task_id``, which only the run
    that owns it set (*run_task_id*; the sweep passes None for whichever run
    owned it). Nothing to claim means the run already finished and wrote its
    report, or the incident was merged: REPORTED, and nothing changes. A run
    with no tool results, or a summary that could not be queued, returns
    UNSUMMARIZED so the caller fails the incident as before. Must stay quick:
    on the time limit it runs inside the last minute.
    """
    from chat.background.continuation import _NOT_EVIDENCE, RCA_STEPS_WHERE, USABLE_EVIDENCE_WHERE

    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:Unfinished]")
                cursor.execute(
                    "SELECT rca_run_task_id, status FROM incidents WHERE id = %s FOR UPDATE",
                    (incident_id,),
                )
                row = cursor.fetchone()
                owner = row[0] if row else None
                if not owner or (run_task_id and owner != run_task_id) or row[1] == "merged":
                    conn.rollback()
                    logger.info("[BackgroundChat] RCA %s already finished or was merged; no partial report", incident_id)
                    return REPORTED
                # Both fragments are fixed SQL with placeholders; nothing is interpolated from input.
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM execution_steps es WHERE "
                    + RCA_STEPS_WHERE + " AND " + USABLE_EVIDENCE_WHERE + ")",
                    (incident_id, sorted(_NOT_EVIDENCE)),
                )
                has_evidence = bool((cursor.fetchone() or [False])[0])
                # The run is over either way: a stale task id would read as a dead
                # worker to the sweep. The reason is what lets a user continue it.
                cursor.execute(
                    """UPDATE incidents
                       SET rca_celery_task_id = NULL, rca_run_task_id = NULL,
                           rca_unfinished_reason = CASE WHEN %s THEN %s ELSE rca_unfinished_reason END
                       WHERE id = %s""",
                    (has_evidence, reason, incident_id),
                )
            conn.commit()
        if not has_evidence:
            logger.info("[BackgroundChat] Unfinished RCA %s gathered no evidence; failing it", incident_id)
            return UNSUMMARIZED
        _update_incident_status_and_aurora(incident_id, "analyzed", "summarizing", user_id=user_id)
        from chat.background.summarization import generate_incident_summary_from_chat

        generate_incident_summary_from_chat.delay(
            incident_id=incident_id,
            user_id=user_id,
            session_id=session_id,
            unfinished_reason=reason,
        )
        logger.warning("[BackgroundChat] RCA %s stopped early (%s); summarizing its partial evidence", incident_id, reason)
        return REPORTED
    except Exception:
        logger.exception("[BackgroundChat] Could not summarize unfinished RCA %s; failing it", incident_id)
        return UNSUMMARIZED


def _report_or_fail_dead_rca(
    user_id: str, incident_id: str, session_id, error_message: str, run_task_id: Optional[str] = None,
) -> None:
    """After the sweep failed an RCA whose worker is gone: report or announce it.

    An RCA that gathered evidence becomes a partial report, like one stopped by
    its time limit. *session_id* is None when the dead run was not the RCA (a
    follow-up chat on an incident that already has its report); that, and a run
    with nothing to report, is announced as failed. *run_task_id* is the dead
    run's own claim: a newer run that owns the RCA since (a continuation) is
    left alone.
    """
    if session_id:
        # The report path leaves the incident 'summarizing', so the sweep's own
        # cascade (which keys on 'error') would no longer stop these spinning.
        _mark_inflight_findings_failed(incident_id, user_id, "worker stopped")
        if _summarize_unfinished_investigation(
            incident_id, user_id, str(session_id), "interrupted", run_task_id=run_task_id,
        ) == REPORTED:
            return
    try:
        from utils.notifications.dispatcher import notify_investigation_failed
        notify_investigation_failed(user_id, incident_id, error_message=error_message)
    except Exception:
        logger.exception("[CleanupOrphans] Failed to send failed notification for incident %s", incident_id)


def _end_unsummarized_run(incident_id: str, user_id: str, is_continued: bool) -> None:
    """Set the status of an RCA that stopped and could not be summarized.

    A continuation leaves the report of the run it continued in place, so the
    incident goes back to that report and can be continued again. Anything else
    has no report and is an error.
    """
    _update_incident_aurora_status(incident_id, "complete" if is_continued else "error", user_id=user_id)


def _rca_is_complete(incident_id: str, user_id: str) -> bool:
    """Whether the incident's investigation has finished with its report. One whose
    report is being written again right now (by an earlier question) has: what this
    question added is then written after it."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:RcaComplete]"):
                return False
            cursor.execute("SELECT aurora_status FROM incidents WHERE id = %s", (incident_id,))
            row = cursor.fetchone()
    except Exception:
        logger.warning("[BackgroundChat] Could not read the status of incident %s", incident_id, exc_info=True)
        return False
    status = row[0] if row else None
    if status != "summarizing":
        return status == "complete"
    from chat.background.summarization import _has_completed_report
    return _has_completed_report(incident_id, user_id)


def _mark_inflight_findings_failed(incident_id: str, user_id: str, reason: str) -> int:
    """Mark every still-running rca_findings row for this incident as terminal.

    Called from the parent task's except handlers so the sub-agent UI rows stop
    spinning when the orchestrator itself fails — without this, children stay
    status='running' forever even after incidents.aurora_status flips to 'error'.
    """
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:FindingsCleanup]"):
                    return 0
                cursor.execute(
                    """UPDATE rca_findings
                       SET status = 'timeout',
                           completed_at = NOW(),
                           error_message = COALESCE(error_message, %s)
                       WHERE incident_id = %s AND status = 'running'""",
                    (reason, incident_id),
                )
                rowcount = cursor.rowcount
            conn.commit()
            if rowcount:
                logger.info(
                    f"[BackgroundChat] Marked {rowcount} in-flight rca_findings as timeout for incident {incident_id}"
                )
            return rowcount
    except Exception as e:
        logger.error(f"[BackgroundChat] Failed to mark in-flight findings for incident {incident_id}: {e}")
        return 0


def _update_incident_status_and_aurora(
    incident_id: str, status: str, aurora_status: str, user_id: str
) -> None:
    """Advance the RCA stage while preserving a recovery received during investigation."""
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:StatusAndAurora]"):
                    return
                now = datetime.now()
                cursor.execute(
                    """UPDATE incidents
                       SET status = CASE WHEN status = 'resolved' THEN status ELSE %s END,
                           aurora_status = %s,
                           analyzed_at = CASE WHEN %s = 'analyzed' THEN COALESCE(analyzed_at, %s) ELSE analyzed_at END,
                           updated_at = %s
                       WHERE id = %s AND status != 'merged'""",
                    (status, aurora_status, status, now, now, incident_id),
                )
            conn.commit()
            logger.info(f"[BackgroundChat] Updated incident {incident_id} for RCA stage '{aurora_status}'")
    except Exception as e:
        logger.error(f"[BackgroundChat] Failed to update incident {incident_id} status/aurora_status: {e}")


def _determine_severity_from_rca(incident_id: str, session_id: str, user_id: str) -> None:
    """Determine severity from RCA chat if currently unknown."""
    try:
        from chat.backend.agent.llm import LLMManager
        from chat.backend.agent.utils.llm_usage_tracker import tracked_invoke
    except ImportError as ie:
        logger.error(f"[BackgroundChat] Failed to import LLMManager: {ie}")
        return
    
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:Severity]"):
                    return
                cursor.execute("SELECT severity FROM incidents WHERE id = %s", (incident_id,))
                row = cursor.fetchone()
                if not row or row[0] not in (None, 'unknown'):
                    return  # Severity already set
                
                cursor.execute("SELECT messages FROM chat_sessions WHERE id = %s", (session_id,))
                msg_row = cursor.fetchone()
                if not msg_row or not msg_row[0]:
                    return
                
                messages = json.loads(msg_row[0]) if isinstance(msg_row[0], str) else msg_row[0]
                transcript = "\n".join([f"{m.get('sender', 'unknown')}: {m.get('text', '')[:200]}" for m in messages[:10] if m.get('text')])
                
                try:
                    # Use LLMManager which creates ChatOpenAI instances successfully
                    # This avoids the langchain.schema import issue by using the same code path as the rest of the app
                    from chat.backend.agent.llm import ModelConfig
                    severity_model = ModelConfig.INCIDENT_REPORT_SUMMARIZATION_MODEL
                    llm_manager = LLMManager()
                    model = llm_manager._get_or_create_model(severity_model)
                    
                    original_temp = model.temperature
                    model.temperature = 0
                    
                    try:
                        prompt = f"""You are assessing the operational severity of an incident based on its investigation.

Severity levels:
- critical: Production outage, service unavailable, data loss, or security breach affecting customers
- high: Degraded service performance, partial outage, or significant impact to user experience
- medium: Performance issues, minor degradation, or non-customer-facing problems
- low: Informational alerts, monitoring tests, or no actual operational impact detected

Assess based ONLY on actual operational impact found during investigation, not alert keywords or titles.

Investigation transcript:
{transcript}

Respond with ONLY ONE WORD: critical, high, medium, or low"""
                        response = tracked_invoke(
                            model,
                            [HumanMessage(content=prompt)],
                            user_id=user_id,
                            session_id=session_id,
                            model_name=severity_model,
                            request_type="severity_determination",
                        )
                    finally:
                        # Restore original temperature
                        model.temperature = original_temp
                except (ImportError, ModuleNotFoundError) as ie:
                    # Catch any import errors - should not happen with LLMManager but just in case
                    error_msg = str(ie)
                    if 'langchain.schema' in error_msg or 'langchain_schema' in error_msg.lower():
                        logger.warning(
                            f"[BackgroundChat] Skipping severity determination due to langchain.schema compatibility issue. "
                            f"Error: {error_msg}"
                        )
                    else:
                        logger.error(f"[BackgroundChat] Import/Module error: {ie}")
                    return
                except Exception as llm_error:
                    logger.error(f"[BackgroundChat] Error calling LLM for severity determination: {llm_error}")
                    return
                
                # Safely extract content from response - handle both AIMessage and dict responses
                # Also handle Gemini thinking model responses (list with thinking/text blocks)
                if hasattr(response, 'content'):
                    severity_raw = extract_text_from_content(response.content).strip().lower()
                elif isinstance(response, dict):
                    severity_raw = str(response.get('content', '')).strip().lower()
                else:
                    severity_raw = str(response).strip().lower()
                
                # Extract severity level from response (handles cases where LLM wraps answer)
                severity = None
                for level in ('critical', 'high', 'medium', 'low'):
                    if level in severity_raw:
                        severity = level
                        break
                
                if severity:
                    cursor.execute("UPDATE incidents SET severity = %s, updated_at = %s WHERE id = %s", (severity, datetime.now(), incident_id))
                    conn.commit()
                    logger.info(f"[BackgroundChat] Set incident {incident_id} severity to '{severity}' from RCA")
                else:
                    logger.warning(f"[BackgroundChat] Could not parse severity from LLM response: {severity_raw}")
    except Exception as e:
        logger.error(f"[BackgroundChat] Failed to determine severity: {e}")


def _update_incident_status(incident_id: str, status: str, user_id: str) -> None:
    """Update incident status when RCA completes.
    
    Args:
        incident_id: The incident ID
        status: New status ('investigating', 'analyzed')
        user_id: The user ID (required for RLS)
    
    Note: Will NOT update if current status is 'merged' to preserve merge state.
    """
    
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:IncidentStatus]"):
                    return
                cursor.execute(
                    """
                    UPDATE incidents 
                    SET status = %s, 
                        analyzed_at = CASE WHEN %s = 'analyzed' THEN %s ELSE analyzed_at END,
                        updated_at = %s
                    WHERE id = %s AND status != 'merged'
                    """,
                    (status, status, datetime.now(), datetime.now(), incident_id)
                )
                rows_updated = cursor.rowcount
            conn.commit()
            if rows_updated > 0:
                logger.info(f"[BackgroundChat] Updated incident {incident_id} status to '{status}' (rows={rows_updated})")
            else:
                logger.info(f"[BackgroundChat] Skipped status update for incident {incident_id} (likely merged)")
    except Exception as e:
        logger.error(f"[BackgroundChat] Failed to update incident {incident_id} status to '{status}': {e}")


_CODE_FENCE = "```"


def _close_dangling_code_fence(text: str) -> str:
    """Close a code block left open by truncation, else Slack eats the rest of the message."""
    if text.count(_CODE_FENCE) % 2 == 0:
        return text
    return text + ("" if text.endswith("\n") else "\n") + _CODE_FENCE


def _answer_saved_this_turn(user_id: str, session_id: str) -> bool:
    """Whether the session's newest message is an answer: one saved after the
    question of this turn. A run can end without one (an empty reply), and the
    newest answer in a session that is carried on is then an earlier turn's.
    A failed read counts as none: the error is sent, never an answer of unknown age."""
    try:
        return bool(_last_saved_assistant_text(user_id, session_id, "[BackgroundChat:AnswerSaved]",
                                               this_turn=True))
    except Exception:
        logger.warning("[BackgroundChat] Could not read the answer of session %s", session_id, exc_info=True)
        return False


def _last_saved_assistant_text(user_id: str, session_id: str, log_prefix: str,
                               this_turn: bool = False) -> Optional[str]:
    """Last bot/assistant message already stored on the session, if any.
    `this_turn`: only one saved after the last message of the user."""
    with db_pool.get_admin_connection() as conn:
        with conn.cursor() as cursor:
            set_rls_context(cursor, conn, user_id, log_prefix=log_prefix)
            cursor.execute("SELECT messages FROM chat_sessions WHERE id = %s", (session_id,))
            row = cursor.fetchone()
            if not row or not row[0]:
                return None
            messages = row[0]
            if isinstance(messages, str):
                messages = json.loads(messages)
            return _newest_answer(messages, this_turn) if isinstance(messages, list) else None


def _last_text_of_theirs(user_id: str, session_id: str) -> str:
    """What the person wrote last in this chat, or ''."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:TextResponse]")
        cursor.execute("""SELECT m->>'text' FROM chat_sessions, jsonb_array_elements(messages) WITH ORDINALITY AS a(m, n)
                          WHERE id = %s AND m->>'sender' = 'user' ORDER BY n DESC LIMIT 1""", (session_id,))
        row = cursor.fetchone()
    return (row and row[0]) or ""


def _is_alert_card(msg: dict) -> bool:
    """A correlated alert saved to the chat: a bot message with no text of its own."""
    calls = msg.get("toolCalls")
    return (not msg.get("text") and isinstance(calls, list) and bool(calls)
            and all(isinstance(c, dict) and c.get("tool_name") == "rca_context_update" for c in calls))


def _newest_answer(messages: list, this_turn: bool) -> Optional[str]:
    for msg in reversed(messages):
        # An alert can be saved after the answer; it is not what the run said. Nor is the result of a
        # background run that was added to the chat meanwhile (late_reply): that went out by itself.
        if not isinstance(msg, dict) or _is_alert_card(msg) or msg.get("late_reply"):
            continue
        if msg.get("sender") in ("bot", "assistant"):
            text = msg.get("text") or msg.get("content")
            return text if isinstance(text, str) and text else None
        if this_turn and msg.get("sender") == "user":
            return None
    return None


def _send_response_to_slack(
    user_id: str,
    session_id: str,
    trigger_metadata: Dict[str, Any],
    fallback_text: Optional[str] = None,
    force_text: Optional[str] = None,
) -> bool:
    """Send Aurora's response back to the Slack channel after background chat completes.

    Returns True if a message was actually posted, False otherwise.
    """
    try:
        from connectors.slack_connector.client import get_slack_client_for_user
        from routes.slack.slack_events_helpers import format_response_for_slack
        
        channel = trigger_metadata.get('channel')
        thread_ts = trigger_metadata.get('thread_ts')
        thinking_message_ts = trigger_metadata.get('thinking_message_ts')
        source = trigger_metadata.get('source')
        
        if not channel:
            logger.warning(f"[BackgroundChat] No Slack channel in trigger_metadata for session {session_id}")
            return False

        # A killed worker may have saved a partial draft. That is not the answer.
        if force_text:
            last_assistant_message = force_text
        else:
            last_assistant_message = _last_saved_assistant_text(
                user_id, session_id, "[BackgroundChat:SlackResponse]",
            )
            # Guardrail block may leave no assistant message — use caller-provided fallback
            if not last_assistant_message and fallback_text:
                last_assistant_message = fallback_text
            if not last_assistant_message:
                logger.warning(
                    f"[BackgroundChat] No assistant message found in session {session_id}"
                )
                return False

        # Format the response for Slack (markdown conversion, length limits, etc.)
        formatted_message = format_response_for_slack(last_assistant_message)
        
        # For slack_button source, preserve the execution context
        if source == 'slack_button':
            suggestion_id = trigger_metadata.get('suggestion_id')
            
            # Get user info and suggestion details for proper attribution
            try:
                with db_pool.get_admin_connection() as conn:
                    with conn.cursor() as cursor:
                        # No RLS needed — users + incident_suggestions not RLS-protected
                        cursor.execute(
                            "SELECT email FROM users WHERE id = %s",
                            (user_id,)
                        )
                        user_row = cursor.fetchone()
                        username = "user"
                        if user_row and user_row[0]:
                            user_email = user_row[0]
                            # Extract username from email (before @)
                            username = user_email.split('@')[0] if '@' in user_email else user_email
                        
                        # Get suggestion title and command
                        suggestion_title = None
                        suggestion_command = None
                        if suggestion_id:
                            cursor.execute(
                                "SELECT title, command FROM incident_suggestions WHERE id = %s",
                                (suggestion_id,)
                            )
                            sugg_row = cursor.fetchone()
                            if sugg_row:
                                suggestion_title = sugg_row[0]
                                suggestion_command = sugg_row[1]
                        
                        # Build attribution header with separator
                        header_lines = ["━━━━━━━━━━━━━━"]
                        if suggestion_title:
                            # Make title prominent with underline effect
                            header_lines.append(f"*{suggestion_title}*")
                            header_lines.append("─" * min(len(suggestion_title), 50))  # Underline
                        header_lines.append(f"_Executed by {username}_")
                        if suggestion_command:
                            cmd_display = suggestion_command[:100] + '...' if len(suggestion_command) > 100 else suggestion_command
                            header_lines.append(f"`{cmd_display}`")
                        header_lines.append("")  # Empty line before results
                        
                        attribution = "\n".join(header_lines)
                        formatted_message = f"{attribution}\n{formatted_message}"
                        
            except Exception as e:
                logger.warning(f"[BackgroundChat] Could not get execution context for attribution: {e}")
        
        # Get Slack client and send the response
        client = get_slack_client_for_user(user_id)
        if not client:
            logger.error(f"[BackgroundChat] Could not get Slack client for user {user_id}")
            return False
        
        # Slack messages have a ~3000 char limit for update_message
        SLACK_MSG_LIMIT = 2900
        # Always point back at the session: the Slack reply is a clipped view, and
        # this link is the only way to find the run again in the console.
        frontend_url = os.getenv("FRONTEND_URL", "").rstrip("/")
        session_link = (
            f"\n\n<{frontend_url}/chat?sessionId={session_id}|Open the full response in Aurora>"
            if frontend_url else ""
        )
        if len(formatted_message) + len(session_link) > SLACK_MSG_LIMIT:
            # The link itself says where to go, so the note just marks the cut
            note = "\n\n_...truncated._" if session_link else "\n\n_...truncated. See full results in Aurora._"
            # Reserve room for a closing fence up front — the cut may land inside a
            # code block, and an unclosed fence swallows the note and link as plain text.
            budget = max(SLACK_MSG_LIMIT - len(session_link) - len(note) - len("\n" + _CODE_FENCE), 0)
            formatted_message = _close_dangling_code_fence(formatted_message[:budget]) + note
        formatted_message += session_link

        # Update the "Thinking..." message if we have the timestamp, otherwise send a new message
        if thinking_message_ts:
            client.update_message(
                channel=channel,
                ts=thinking_message_ts,
                text=formatted_message
            )
        else:
            # Fallback: send as new message if we don't have the thinking message timestamp
            client.send_message(
                channel=channel,
                text=formatted_message,
                thread_ts=thread_ts
            )
        
        return True

    except Exception as e:
        logger.error(f"[BackgroundChat] Error sending response to Slack: {e}", exc_info=True)
        raise


def _send_response_to_teams(
    user_id: str,
    session_id: str,
    trigger_metadata: Dict[str, Any],
    fallback_text: Optional[str] = None,
    force_text: Optional[str] = None,
) -> bool:
    """Post Aurora's reply back to the Teams channel that triggered the session."""
    try:
        from connectors.teams_connector.client import get_teams_client_for_user

        team_id = trigger_metadata.get("team_id")
        channel_id = trigger_metadata.get("channel_id")
        reply_to_id = trigger_metadata.get("reply_to_id")
        # A DM has no team, but can still be answered in its own conversation
        can_reply_in_conversation = bool(
            trigger_metadata.get("service_url") and trigger_metadata.get("conversation_id")
        )
        if not channel_id or (not team_id and not can_reply_in_conversation):
            logger.warning("[BackgroundChat] Missing Teams team_id/channel_id for session %s", session_id)
            return False

        # A killed worker may have saved a partial draft. That is not the answer.
        if force_text:
            last_assistant_message = force_text
        else:
            last_assistant_message = _last_saved_assistant_text(
                user_id, session_id, "[BackgroundChat:TeamsResponse]",
            )
            if not last_assistant_message:
                last_assistant_message = fallback_text
            if not last_assistant_message:
                return False

        from connectors.teams_connector.bot_client import (
            send_message_to_team_channel,
            send_reply_in_conversation,
            tenant_id_for_aurora_user,
            update_activity_in_conversation,
        )

        tenant_id = tenant_id_for_aurora_user(user_id)
        if not tenant_id:
            return False
        from routes.teams.teams_events_helpers import format_response_for_teams

        text = format_response_for_teams(last_assistant_message)
        if not text:
            return False
        service_url = trigger_metadata.get("service_url")
        conversation_id = trigger_metadata.get("conversation_id")
        thinking_activity_id = trigger_metadata.get("thinking_activity_id")
        # Replace the "Thinking…" placeholder when we have its activity id.
        if service_url and conversation_id and thinking_activity_id:
            try:
                update_activity_in_conversation(
                    service_url=service_url,
                    conversation_id=conversation_id,
                    activity_id=thinking_activity_id,
                    text=text,
                )
                _record_teams_reply_delivered(user_id)
                return True
            except Exception:
                logger.warning(
                    "[BackgroundChat] Teams activity update failed; posting new message",
                    exc_info=True,
                )
        # Prefer in-thread reply on the same Bot Framework conversation (@mention path).
        if service_url and conversation_id:
            send_reply_in_conversation(
                service_url=service_url,
                conversation_id=conversation_id,
                text=text,
                reply_to_id=reply_to_id,
            )
        else:
            # No conversation to reply in, and the mention's id isn't a thread root — post top-level
            send_message_to_team_channel(
                tenant_id=tenant_id,
                team_id=team_id,
                channel_id=channel_id,
                text=text,
                service_url=service_url,
            )
        _record_teams_reply_delivered(user_id)
        return True
    except Exception as e:
        logger.error("[BackgroundChat] Error sending response to Teams: %s", e, exc_info=True)
        return False


def _record_teams_reply_delivered(user_id: str) -> None:
    try:
        from routes.teams.teams_routes import record_teams_bot_reply_delivered

        record_teams_bot_reply_delivered(user_id)
    except Exception:
        logger.warning("Failed to record Teams bot reply timestamp", exc_info=True)


def _with_whole_links(user_id: str, answer: str) -> str:
    """*answer* with each incident link a model shortened made whole again, or left out when it fits no one incident."""
    def whole(link: "re.Match") -> str:
        from utils.validation import is_valid_uuid
        start, incident_id, rest = link.groups()
        if is_valid_uuid(incident_id) or not (incident_id or rest.strip(".!?*_")):  # the list of them all
            return link.group(0)
        found = []
        try:
            if len(incident_id) >= 6:
                with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
                    org_id = set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:TextResponse]")
                    cursor.execute("SELECT id::text FROM incidents WHERE org_id = %s AND id::text LIKE %s LIMIT 2",
                                   (org_id, incident_id.lower() + "%"))
                    found = cursor.fetchall()
        except Exception:
            logger.warning("[BackgroundChat:TextResponse] Could not complete a link", exc_info=True)
        ends = re.search(r"[.!?*_]*$", rest).group() if not re.search(r"\.\.|\u2026", rest) else ""
        return start + found[0][0] + ends if len(found) == 1 else "(in Aurora)" + ends
    aurora = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")  # never PagerDuty's or incident.io's own links
    if not aurora:
        return answer
    host = re.escape(aurora.split("://", 1)[-1])
    answer = re.sub(r"(?<![\w.@/-])((?:https?://)?%s/incidents/)([0-9a-f-]*)([^\s)\],]*)" % host, whole, answer, flags=re.IGNORECASE)
    return re.sub(r"\[([^\]]*)\]\(\(in Aurora\)\)", r"\1 (in Aurora)", answer)


def _send_response_to_text(
    user_id: str,
    session_id: str,
    trigger_metadata: Dict[str, Any],
    fallback_text: Optional[str] = None,
    force_text: Optional[str] = None,
) -> bool:
    """Text Aurora's reply back to the phone that asked."""
    try:
        phone = trigger_metadata.get("phone")
        if not phone:
            logger.warning("[BackgroundChat] Missing phone for text session %s", session_id)
            return False

        # A killed worker may have saved a partial draft. That is not the answer.
        # Nor is what an earlier turn of the conversation saved.
        if force_text:
            from utils.notifications import text_turns
            if text_turns.is_answered(trigger_metadata.get("turn")):
                return True  # what failed came after the answer
            # They are told to try again: a YES that had not started is over too.
            waiting_yes.heard(user_id, session_id, phone, "no")
        answer = waits = None
        if not force_text:
            answer = _last_saved_assistant_text(
                user_id, session_id, "[BackgroundChat:TextResponse]", this_turn=True,
            )
            waits = waiting_yes.question(user_id, session_id, trigger_metadata)
        if not answer and not waits:
            # "Please try again" would be wrong for a change that has run.
            answer = (waiting_yes.unsure(user_id, session_id) or force_text
                      or fallback_text and (waiting_yes.nothing_waited(_last_text_of_theirs(user_id, session_id)) or fallback_text))
            if not answer:
                return False

        from utils.notifications.text_recipients import find_sender
        from utils.notifications.text_service import reply_text, send_text

        # They may have said STOP, or left the organization, while Aurora was
        # working. And the number may have been confirmed for someone else since:
        # the answer belongs to the member who asked, not to the phone.
        owner = find_sender(phone)
        if not owner or not owner["is_enabled"] or owner["user_id"] != user_id:
            return False
        body = reply_text(waiting_yes.without_yes(_with_whole_links(user_id, answer), waits), session_id) if answer else ""
        if waits:
            body = ("%s\n\n%s" % (body, waits["text"])).strip()  # after the cut: the change is always whole
        sent = bool(body) and send_text(phone, body)
        if sent and waits:
            waiting_yes.asked(user_id, session_id, waits["ask_id"])
        elif sent:
            waiting_yes.unsure(user_id, session_id)  # told: a later failure must not tell it again
        return sent
    except Exception:
        logger.exception("[BackgroundChat] Error sending response by text")
        return False


def _send_response_to_google_chat(
    user_id: str,
    session_id: str,
    trigger_metadata: Dict[str, Any],
    fallback_text: Optional[str] = None,
    force_text: Optional[str] = None,
) -> bool:
    """Send Aurora's response back to Google Chat after background chat completes.

    Returns True only when a message was actually posted/updated, False on the
    early-return paths (no space, no assistant text, no client) so the caller can
    fall back (resolve the "Thinking…" placeholder) instead of assuming success.
    """
    try:
        from routes.google_chat.google_chat_events_helpers import format_response_for_google_chat

        space_name = trigger_metadata.get('space_name')
        thread_key = trigger_metadata.get('thread_key')
        thinking_message_name = trigger_metadata.get('thinking_message_name')
        source = trigger_metadata.get('source')

        if not space_name:
            logger.warning(f"[BackgroundChat] No Google Chat space in trigger_metadata for session {session_id}")
            return False

        # A killed worker may have saved a partial draft. That is not the answer.
        if force_text:
            last_assistant_message = force_text
        else:
            last_assistant_message = _last_saved_assistant_text(
                user_id, session_id, "[BackgroundChat:GoogleChatResponse]",
            )
            if not last_assistant_message and fallback_text:
                last_assistant_message = fallback_text
            if not last_assistant_message:
                logger.warning(
                    f"[BackgroundChat] No assistant message found in session {session_id}"
                )
                return False

        formatted_message = format_response_for_google_chat(last_assistant_message)

        if source == 'google_chat_button':
            clicker_name = trigger_metadata.get('clicker_name')
            suggestion_title = trigger_metadata.get('suggestion_title')
            suggestion_command = trigger_metadata.get('suggestion_command')

            header_lines = ["━━━━━━━━━━━━━━"]
            if suggestion_title:
                header_lines.append(f"*{suggestion_title}*")
                header_lines.append("─" * min(len(suggestion_title), 50))
            if clicker_name:
                header_lines.append(f"_Executed by {clicker_name}_")
            if suggestion_command:
                cmd_display = suggestion_command[:100] + '...' if len(suggestion_command) > 100 else suggestion_command
                header_lines.append(f"`{cmd_display}`")
            header_lines.append("")

            attribution = "\n".join(header_lines)
            formatted_message = f"{attribution}\n{formatted_message}"

        client = get_chat_app_client()
        if not client:
            logger.error(f"[BackgroundChat] Could not get Google Chat client for user {user_id}")
            return False

        if thinking_message_name:
            client.update_message(
                message_name=thinking_message_name,
                text=formatted_message
            )
        else:
            client.send_message(
                space_name=space_name,
                text=formatted_message,
                thread_key=thread_key
            )

        # A message was actually posted/updated.
        return True

    except Exception as e:
        logger.error(f"[BackgroundChat] Error sending response to Google Chat: {e}", exc_info=True)
        raise


def create_background_chat_session(
    user_id: str,
    title: str,
    trigger_metadata: Optional[Dict[str, Any]] = None,
    incident_id: Optional[str] = None,
    question: Optional[str] = None,
    org_id: Optional[str] = None,
) -> str:
    """Create a new chat session for a background chat.
    
    This creates the session in the database before the background task runs,
    ensuring the chat appears in the user's chat history immediately.
    
    Args:
        user_id: The user ID
        title: Title for the chat session; cut to fit the column when it is longer
        trigger_metadata: Optional metadata about the trigger source
        incident_id: Optional incident ID to link this chat session to
        org_id: The org this session is for. When given and the user is no longer
            in it, no session is created and ValueError is raised.
    
    Returns:
        The created session ID
    """
    session_id = str(uuid.uuid4())
    # Here and not at the callers: every alert source builds its title from the
    # alert's own, and a queued start is retried with the title it was queued with.
    title = fit_title(title)
    
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                # No RLS needed — users not RLS-protected
                cursor.execute("SELECT org_id FROM users WHERE id = %s", (user_id,))
                row = cursor.fetchone()
                expected_org_id = org_id
                org_id = row[0] if row and row[0] else None

                if not org_id:
                    logger.warning("No org_id found for user %s in background task session creation", user_id)
                    raise ValueError(f"Missing org_id for user {user_id}")
                if expected_org_id and str(org_id) != str(expected_org_id):
                    # The caller gathered what this session will hold in one org. A user
                    # who has since moved to another must not carry it there.
                    raise ValueError(f"User {user_id} is no longer in the org this session is for")
                
                if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:session]"):
                    raise ValueError(f"Failed to set RLS context for user {user_id}")
                
                # Create the session with initial metadata and in_progress status
                ui_state = {
                    "selectedMode": "ask",
                    "isBackground": True,
                }
                if trigger_metadata:
                    ui_state["triggerMetadata"] = trigger_metadata
                
                initial_messages = []
                if question:
                    initial_messages.append({"sender": "user", "text": question})

                from utils.auth.viewer_run import new_chat_share_token
                from utils.run_identity import started_by_aurora
                cursor.execute("""
                    INSERT INTO chat_sessions (id, user_id, org_id, title, messages, ui_state, created_at, updated_at, is_active, status, incident_id, share_token, started_by_aurora)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    session_id,
                    user_id,
                    org_id,
                    title,
                    json.dumps(initial_messages),
                    json.dumps(ui_state),
                    datetime.now(),
                    datetime.now(),
                    True,
                    "in_progress",
                    incident_id,
                    new_chat_share_token(org_id, cursor),
                    started_by_aurora(trigger_metadata),
                ))
            conn.commit()
            
            logger.info(f"[BackgroundChat] Created session {sanitize(session_id)} for user {sanitize(user_id)} org {sanitize(org_id)} (status=in_progress, incident_id={sanitize(incident_id)})")
            
    except Exception as e:
        logger.exception(f"[BackgroundChat] Failed to create session: {e}")
        raise
    
    return session_id

def _record_rca_error(cursor, incident_id: str, user_id: str) -> None:
    """Write an rca_error lifecycle event, wrapped in a savepoint to avoid aborting the caller."""
    try:
        from utils.auth.stateless_auth import get_org_id_for_user
        org_id = get_org_id_for_user(user_id)
        cursor.execute("SAVEPOINT sp_rca_err")
        cursor.execute(
            """INSERT INTO incident_lifecycle_events
               (incident_id, user_id, org_id, event_type, new_value)
               VALUES (%s, %s, %s, %s, %s)""",
            (incident_id, user_id, org_id, 'rca_error', 'error')
        )
        cursor.execute("RELEASE SAVEPOINT sp_rca_err")
    except Exception as e:
        try:
            cursor.execute("ROLLBACK TO SAVEPOINT sp_rca_err")
        except Exception as rollback_err:
            logger.debug("[Cleanup] Rollback failed for incident %s: %s", incident_id, rollback_err)
        logger.debug("[Cleanup] Failed to record rca_error for incident %s: %s", incident_id, e)


def _is_task_dead(task_id: str, last_activity, threshold, cursor=None, incident_id=None) -> bool:
    """Check whether a Celery task is no longer running.

    A live worker writes the session's ``heartbeat_at`` every 30 seconds for as
    long as the task runs (``chat.background.liveness``), whatever the model or
    the tools are doing. *last_activity* includes it, so activity newer than
    *threshold* means the task is running, and that holds through a long model
    step, where nothing else moves.

    Without a recent beat, the older evidence still counts, for a worker that
    predates the heartbeat: a running ``execution_steps`` tool call or a running
    ``rca_findings`` sub-agent.
    """
    result = celery_app.AsyncResult(task_id)
    if result.state in ('FAILURE', 'REVOKED'):
        return True
    if last_activity and last_activity >= threshold:
        # Also covers a task that outlives result_expires: its stored state
        # falls back to PENDING while the worker is still running it.
        return False
    if result.state == 'PENDING' and result.result is None:
        return True
    if result.state == 'STARTED' and last_activity and last_activity < threshold:
        if cursor and incident_id:
            cursor.execute("""
                SELECT 1 FROM execution_steps
                WHERE incident_id = %s AND status = 'running'
                LIMIT 1
            """, (incident_id,))
            if cursor.fetchone():
                return False
            cursor.execute("""
                SELECT 1 FROM rca_findings
                WHERE incident_id = %s AND status = 'running'
                LIMIT 1
            """, (incident_id,))
            if cursor.fetchone():
                return False
        return True
    return False


# A worker beats every 30 seconds (chat.background.liveness), so ten missed
# beats in a row means it is gone. A session no worker has beaten yet may
# still be queued behind long investigations, so it keeps the old allowance.
_DEAD_WORKER_MINUTES = 5
_NEVER_STARTED_MINUTES = 20
# A report is written within minutes, waiting for another one included. An incident
# still 'summarizing' after this lost the worker writing it.
_STALLED_REPORT_MINUTES = 30
# Alert RCAs deliberately held back (rca_dispatch.py): never started, never lost.
_NOT_YET_INVESTIGATED = ('queued',)


def _db_now(cursor) -> datetime:
    """The database's clock, in the naive form the TIMESTAMP columns use.

    Heartbeats are written with NOW(), so the thresholds compared against them
    come from the same clock: skew with the worker's clock cannot fake a live
    or a dead worker.
    """
    cursor.execute("SELECT LOCALTIMESTAMP")
    return cursor.fetchone()[0]


# A session whose worker is gone: it stopped beating, or it was never picked up
# within the queue allowance. Parameters: dead-worker threshold, never-started threshold.
_WORKER_GONE_SQL = """(
    (heartbeat_at IS NOT NULL AND GREATEST(heartbeat_at, updated_at) < %s)
    OR (heartbeat_at IS NULL AND updated_at < %s)
)"""


# The sessions of one user whose worker is gone, each with the incident whose
# investigation died with it. Parameters: user, then those of _WORKER_GONE_SQL.
# An investigation that has ended (with a report, in error, or refused by the usage
# limit) did not die with its session: a question asked about it afterwards did.
_STALE_SESSIONS_SQL = """
    SELECT cs.id, i.id as incident_id, i.rca_celery_task_id,
           i.rca_run_task_id
    FROM chat_sessions cs
    LEFT JOIN incidents i ON i.aurora_chat_session_id = cs.id::uuid
         AND COALESCE(i.aurora_status, '') NOT IN ('complete', 'summarizing', 'error', 'hook_blocked', 'queued', 'idle')
    WHERE cs.status = 'in_progress' AND cs.user_id = %s
      AND (
          (cs.heartbeat_at IS NOT NULL AND GREATEST(cs.heartbeat_at, cs.updated_at) < %s)
          OR (cs.heartbeat_at IS NULL AND cs.updated_at < %s)
      )
"""

# Ends the reports of one user that nobody is writing any more, in one statement,
# so that a report saved meanwhile is never written over: an incident that has had
# a complete report goes back to it, any other ends as a failed summary. The time
# of the summary is left alone, so a report that does arrive late is still saved.
# Parameters: the failed summary's text, user, the time before which a report
# still being written is lost.
_END_STALLED_REPORTS_SQL = """
    UPDATE incidents i SET
        aurora_status = CASE WHEN stalled.reported THEN 'complete' ELSE 'error' END,
        aurora_summary = CASE WHEN stalled.reported THEN i.aurora_summary ELSE %s END,
        status = CASE WHEN NOT stalled.reported AND i.status = 'investigating' THEN 'analyzed' ELSE i.status END,
        analyzed_at = COALESCE(i.analyzed_at, NOW()),
        updated_at = NOW()
    FROM (
        SELECT s.id, EXISTS (
            SELECT 1 FROM incident_lifecycle_events e
            WHERE e.incident_id = s.id AND e.event_type = 'rca_completed'
        ) AS reported
        FROM incidents s
        WHERE s.user_id = %s AND s.aurora_status = 'summarizing' AND s.status != 'merged' AND s.updated_at < %s
        FOR UPDATE OF s
    ) stalled
    WHERE i.id = stalled.id
    RETURNING i.id, stalled.reported
"""
_STALLED_REPORT_TEXT = "Summary generation was interrupted. View investigation chat for details."

# Of the chats with questions waiting, those of one user that have had no run for
# a while. Parameters: user, the chats' ids, the time before which a run is over.
_FINISHED_CHATS_SQL = """
    SELECT id FROM chat_sessions
    WHERE user_id = %s AND id = ANY(%s) AND status NOT IN ('in_progress', 'cancelled') AND updated_at < %s
"""


def _announce_unwritten_report(user_id: str, incident_id: str, reported: bool) -> None:
    """Tell whoever waits for a report the sweep ended.

    The investigation's own report (none was ever completed): the failure, as when
    the summary fails. An incident that keeps an earlier report: nothing, unless a
    continuation was writing, whose Slack notice still says it is continuing. A
    follow-up's rewrite is not news.
    """
    try:
        if reported:
            from utils.notifications.slack_notification_service import finish_continue_notice
            finish_continue_notice(user_id, {"incident_id": incident_id}, failed=True)
        else:
            from utils.notifications.dispatcher import notify_investigation_failed
            notify_investigation_failed(user_id, incident_id, error_message=_STALLED_REPORT_TEXT)
    except Exception:
        logger.exception("[BackgroundChat:Cleanup] Failed to announce the unwritten report of %s", incident_id)


def _beat_since(cursor, session_id: str, threshold: datetime) -> bool:
    """Lock the session row and say whether its worker beat since *threshold*.

    The lock holds until the sweep commits, so a beat cannot land between this
    check and the session being failed: the worker's UPDATE waits, then finds
    the session no longer in progress.
    """
    cursor.execute(
        "SELECT heartbeat_at >= %s FROM chat_sessions WHERE id = %s FOR UPDATE",
        (threshold, session_id),
    )
    row = cursor.fetchone()
    return bool(row and row[0])


def _revoke_dead_task(task_id: Optional[str]) -> None:
    """Stop a task the sweep has given up on, if a worker is still running it.

    A dead worker has nothing to stop. A live one stuck in a blocking call is
    still holding a worker slot, and would otherwise run to the hard time limit
    and could still post a result after the incident was failed.
    """
    if not task_id:
        return
    try:
        celery_app.control.revoke(task_id, terminate=True)
    except Exception:
        logger.warning("[BackgroundChat:Cleanup] Could not revoke task %s", task_id, exc_info=True)


def _affected_users(cursor):
    """Return user_ids that could have stale work. users table has no RLS."""
    cursor.execute("SELECT DISTINCT id FROM users WHERE org_id IS NOT NULL")
    return [r[0] for r in cursor.fetchall()]


# A non-array messages value must not abort the sweep; leave the column alone.
_ORPHAN_SESSION_UPDATE = """
    UPDATE chat_sessions
    SET status = 'failed',
        updated_at = NOW(),
        messages = CASE
            WHEN messages IS NULL OR jsonb_typeof(messages) = 'array' THEN
                COALESCE(messages, '[]'::jsonb) || jsonb_build_array(
                    jsonb_build_object(
                        'sender', 'bot',
                        'text', %s,
                        'message_number', jsonb_array_length(COALESCE(messages, '[]'::jsonb)) + 1
                    )
                )
            ELSE messages
        END
    WHERE {where}
    RETURNING id, ui_state
"""


def _trigger_metadata_from_ui_state(ui_state) -> Dict[str, Any]:
    if isinstance(ui_state, str):
        try:
            ui_state = json.loads(ui_state)
        except (TypeError, ValueError):
            return {}
    if not isinstance(ui_state, dict):
        return {}
    meta = ui_state.get("triggerMetadata")
    return meta if isinstance(meta, dict) else {}


def _claim_orphaned_sessions(cursor, where: str, params: tuple) -> list:
    """Fail in-progress sessions and store an error the next page load can show.

    Only rows still in_progress are flipped, so a second sweep does not post
    the error again.
    """
    cursor.execute(
        _ORPHAN_SESSION_UPDATE.format(where=where),
        (_WORKER_LOST_REPLY, *params),
    )
    return cursor.fetchall()


_CHAT_REPLY_SOURCES = frozenset({"slack", "slack_button", "google_chat", "google_chat_button", "teams", "text"})

# Merges into ui_state.triggerMetadata; a non-object value there is replaced.
_REPLY_TARGET_MERGED = """jsonb_set(
        CASE WHEN jsonb_typeof(ui_state) = 'object' THEN ui_state ELSE '{}'::jsonb END,
        '{triggerMetadata}',
        CASE WHEN jsonb_typeof(ui_state->'triggerMetadata') = 'object'
             THEN ui_state->'triggerMetadata' ELSE '{}'::jsonb END || %s::jsonb
    )"""
_REMEMBER_REPLY_TARGET_SQL = f"UPDATE chat_sessions SET ui_state = {_REPLY_TARGET_MERGED} WHERE id = %s"
# Parameters: the run's reply target as JSON or NULL (twice), the session.
_REOPEN_SQL = f"""
    UPDATE chat_sessions
    SET status = 'in_progress', heartbeat_at = NULL, updated_at = NOW(),
        ui_state = CASE WHEN %s::jsonb IS NULL THEN ui_state ELSE {_REPLY_TARGET_MERGED} END
    WHERE id = %s AND status != 'cancelled'
"""


def _remember_reply_target(session_id: Optional[str], user_id: Optional[str],
                           trigger_metadata: Optional[Dict[str, Any]]) -> None:
    """Store where this run's chat reply goes on the session itself.

    The chat handlers create the session before they post the "Thinking…"
    placeholder, so its id (``thinking_message_ts``, ``thinking_message_name``,
    ``thinking_activity_id``) only reaches the task. The cleanup sweep can only
    read the session: without the id it posts a second message and leaves the
    placeholder hanging when the worker dies.
    """
    if not session_id or not user_id or not trigger_metadata:
        return
    if trigger_metadata.get("source") not in _CHAT_REPLY_SOURCES:
        return
    try:
        payload = json.dumps(trigger_metadata, default=str)
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                if not set_rls_context(cursor, conn, user_id, log_prefix="[BackgroundChat:ReplyTarget]"):
                    return
                cursor.execute(_REMEMBER_REPLY_TARGET_SQL, (payload, session_id))
            conn.commit()
    except Exception:
        # Best effort: the run itself does not depend on it.
        logger.warning("[BackgroundChat] Could not store the reply target for session %s",
                       session_id, exc_info=True)


def _notify_orphaned_chat_reply(user_id: str, session_id: str, ui_state) -> None:
    """Replace a Thinking… placeholder the killed worker can no longer update."""
    meta = _trigger_metadata_from_ui_state(ui_state)
    src = meta.get("source")
    try:
        # Same chats the task finally block covers. SIGKILL skips that block.
        if src in ("slack", "slack_button"):
            _send_response_to_slack(
                user_id, session_id, meta, force_text=_WORKER_LOST_REPLY,
            )
        elif src in ("google_chat", "google_chat_button"):
            _send_response_to_google_chat(
                user_id, session_id, meta, force_text=_WORKER_LOST_REPLY,
            )
        elif src == "teams":
            _send_response_to_teams(
                user_id, session_id, meta, force_text=_WORKER_LOST_REPLY,
            )
        elif src == "text":
            _send_response_to_text(
                user_id, session_id, meta, force_text=_WORKER_LOST_REPLY,
            )
        elif src == "team_routing" and meta.get("opening"):
            from utils.notifications import person_alerts
            person_alerts.finish(user_id, meta)
        elif src == "team_routing":
            from utils.notifications import text_routing
            text_routing.finish(meta.get("incident_id"))
            from services.laptop import finding_routes
            finding_routes.finish(user_id, meta.get("incident_id"))
    except Exception:
        logger.exception(
            "[BackgroundChat:Cleanup] Failed to post the interrupted reply for session %s",
            session_id,
        )
    _save_queued_alerts(user_id, session_id)
    if src in ("text", SLACK_QUESTION_SOURCE):
        # The task never reached its end, so it did not hand the turn on. Whether
        # or not the reply above could be sent: the sweep does not come back to
        # this session, and the next question would wait for good.
        try:
            from utils.notifications import text_turns
            text_turns.done(session_id, meta.get("turn"), lost=True)
        except Exception:
            logger.exception("[BackgroundChat:Cleanup] Could not start the next waiting question for session %s",
                             session_id)


def cleanup_orphaned_investigations(threshold_minutes: int = 25) -> int:
    """Mark investigations left in 'running' state by a previous process as failed.

    Intended to be called once on process startup (chatbot or worker).
    Uses AsyncResult to avoid killing investigations whose Celery task is still alive.
    Returns the number of incidents cleaned.
    """
    cleaned = 0
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cursor:
                threshold = _db_now(cursor) - timedelta(minutes=threshold_minutes)
                for uid in _affected_users(cursor):
                    if not set_rls_context(cursor, conn, uid, log_prefix="[StartupCleanup]"):
                        continue
                    cursor.execute("""
                        SELECT id, rca_celery_task_id,
                               COALESCE((SELECT GREATEST(cs.heartbeat_at, cs.updated_at) FROM chat_sessions cs
                                         WHERE cs.id::text = i.aurora_chat_session_id::text), i.updated_at)
                        FROM incidents i
                        WHERE aurora_status = 'running' AND updated_at < %s AND user_id = %s
                    """, (threshold, uid))
                    for inc_id, task_id, last_activity in cursor.fetchall():
                        if task_id and not _is_task_dead(task_id, last_activity, threshold,
                                                         cursor=cursor, incident_id=inc_id):
                            continue
                        cursor.execute("""
                            UPDATE incidents SET aurora_status = 'error', status = CASE WHEN status = 'resolved' THEN status ELSE 'analyzed' END,
                                   analyzed_at = COALESCE(analyzed_at, NOW()),
                                   rca_celery_task_id = NULL, updated_at = NOW()
                            WHERE id = %s AND aurora_status = 'running' AND status != 'merged' RETURNING id
                        """, (inc_id,))
                        if cursor.fetchone():
                            _record_rca_error(cursor, str(inc_id), uid)
                            cleaned += 1
                        conn.commit()
                    # Younger than the window may still be on a live worker.
                    orphaned_sessions = _claim_orphaned_sessions(
                        cursor,
                        "status = 'in_progress' AND GREATEST(heartbeat_at, updated_at) < %s AND user_id = %s",
                        (threshold, uid),
                    )
                    for sid, _ui in orphaned_sessions:
                        _propagate_suggestion_status(str(sid), 'failed')
                    conn.commit()
                    for sid, ui_state in orphaned_sessions:
                        _notify_orphaned_chat_reply(uid, str(sid), ui_state)

        if cleaned:
            logger.info(f"[StartupCleanup] Marked {cleaned} orphaned investigations as error")
    except Exception as e:
        logger.error(f"[StartupCleanup] Failed to clean orphaned investigations: {e}")
    return cleaned


@celery_app.task(name="chat.background.cleanup_stale_sessions")
def cleanup_stale_background_chats() -> Dict[str, Any]:
    """Cleanup background chat sessions stuck in 'in_progress' and incidents
    whose Celery task is no longer alive. Runs every 5 minutes.
    """
    return _sweep_stale_background_chats()


def _sweep_stale_background_chats() -> Dict[str, Any]:
    """The sweep itself, kept off the task decorator so tests can call it."""
    try:
        with db_pool.get_admin_connection() as conn:
            cleaned_count = 0
            dead_task_count = 0
            orphaned_count = 0
            stale_findings_count = 0
            stalled_report_count = 0

            with conn.cursor() as cursor:
                db_now = _db_now(cursor)
                stale_threshold = db_now - timedelta(minutes=_NEVER_STARTED_MINUTES)
                dead_worker_threshold = db_now - timedelta(minutes=_DEAD_WORKER_MINUTES)
                dead_task_threshold = db_now - timedelta(minutes=3)
                # Sub-agent rows are capped at 600s and mark themselves terminal.
                # 35 min is the net for a row that never got that update, not the parent wall clock.
                findings_threshold = db_now - timedelta(minutes=35)

                from utils.notifications import text_turns
                waiting_chats = text_turns.waiting_sessions()
                # Correlated alerts whose save failed when their run ended.
                try:
                    from chat.background.context_updates import save_updates_left_queued
                    save_updates_left_queued()
                except Exception:
                    logger.exception("[BackgroundChat:Cleanup] Could not save the alerts left queued")

                for uid in _affected_users(cursor):
                    if not set_rls_context(cursor, conn, uid, log_prefix="[BackgroundChat:Cleanup]"):
                        continue

                    # --- 1. Stale sessions: the worker stopped beating ---
                    # A live worker writes heartbeat_at every 30 seconds, so 5 quiet
                    # minutes means it is gone. A session never beaten may still be
                    # queued, so it gets the old 20 minutes.
                    cursor.execute(_STALE_SESSIONS_SQL, (uid, dead_worker_threshold, stale_threshold))
                    for session_id, incident_id, stale_task_id, rca_run_task_id in cursor.fetchall():
                        # The claim repeats the staleness test: Postgres re-evaluates an
                        # UPDATE's WHERE after locking the row, so a beat that landed since
                        # the SELECT keeps the session alive.
                        claimed = _claim_orphaned_sessions(
                            cursor,
                            "id = %s AND status = 'in_progress' AND " + _WORKER_GONE_SQL,
                            (session_id, dead_worker_threshold, stale_threshold),
                        )
                        if not claimed:
                            continue
                        cleaned_count += 1
                        _propagate_suggestion_status(str(session_id), 'failed')
                        if incident_id:
                            cursor.execute(
                                """UPDATE incidents SET aurora_status = 'error',
                                       status = CASE WHEN status = 'resolved' THEN status ELSE 'analyzed' END,
                                       analyzed_at = COALESCE(analyzed_at, NOW()), rca_celery_task_id = NULL, updated_at = NOW()
                                   WHERE id = %s AND status != 'merged'""",
                                (incident_id,)
                            )
                            _record_rca_error(cursor, str(incident_id), uid)
                        conn.commit()
                        _revoke_dead_task(stale_task_id)
                        _notify_orphaned_chat_reply(uid, str(session_id), claimed[0][1])
                        if incident_id:
                            _report_or_fail_dead_rca(
                                uid, str(incident_id), session_id if rca_run_task_id else None,
                                "Investigation stalled and was cleaned up", rca_run_task_id,
                            )

                    # --- 2. Dead Celery tasks (task no longer alive in broker) ---
                    cursor.execute("""
                        SELECT i.id, i.rca_celery_task_id, i.aurora_chat_session_id,
                               GREATEST(cs.heartbeat_at, COALESCE(cs.updated_at, i.updated_at)) as last_activity,
                               i.rca_run_task_id
                        FROM incidents i
                        LEFT JOIN chat_sessions cs ON cs.id::text = i.aurora_chat_session_id::text
                        WHERE i.aurora_status = 'running' AND i.rca_celery_task_id IS NOT NULL
                          AND i.updated_at < %s AND i.user_id = %s
                    """, (dead_task_threshold, uid))
                    for inc_id, task_id, session_id, last_activity, rca_run_task_id in cursor.fetchall():
                        if not _is_task_dead(task_id, last_activity, dead_task_threshold,
                                             cursor=cursor, incident_id=inc_id):
                            continue
                        if session_id and _beat_since(cursor, str(session_id), dead_task_threshold):
                            # The worker beat after the check above: it is alive.
                            conn.commit()
                            continue
                        cursor.execute(
                            """UPDATE incidents SET aurora_status = 'error',
                                   status = CASE WHEN status = 'resolved' THEN status ELSE 'analyzed' END,
                                   analyzed_at = COALESCE(analyzed_at, NOW()), rca_celery_task_id = NULL, updated_at = NOW()
                               WHERE id = %s AND aurora_status = 'running' AND status != 'merged' RETURNING id""",
                            (inc_id,)
                        )
                        if not cursor.fetchone():
                            conn.commit()
                            continue
                        claimed_ui = None
                        if session_id:
                            claimed = _claim_orphaned_sessions(
                                cursor, "id = %s AND status = 'in_progress'", (str(session_id),),
                            )
                            if claimed:
                                claimed_ui = claimed[0][1]
                                _propagate_suggestion_status(str(session_id), 'failed')
                        _record_rca_error(cursor, str(inc_id), uid)
                        conn.commit()
                        _revoke_dead_task(task_id)
                        if claimed_ui is not None:
                            _notify_orphaned_chat_reply(uid, str(session_id), claimed_ui)
                        dead_task_count += 1
                        _report_or_fail_dead_rca(
                            uid, str(inc_id), session_id if rca_run_task_id else None,
                            "Investigation worker died unexpectedly", rca_run_task_id,
                        )

                    # --- 2a. Reports that were never written ---
                    # The worker writing a report died, or could not put the incident
                    # back after a refusal: nothing else takes it out of 'summarizing',
                    # where its RCA is neither posted nor asked about.
                    cursor.execute(
                        _END_STALLED_REPORTS_SQL,
                        (_STALLED_REPORT_TEXT, uid, db_now - timedelta(minutes=_STALLED_REPORT_MINUTES)),
                    )
                    stalled_reports = cursor.fetchall()
                    conn.commit()
                    for inc_id, reported in stalled_reports:
                        logger.warning("[BackgroundChat:Cleanup] Report of incident %s was never written; %s",
                                       inc_id, "its earlier report is kept" if reported else "recorded as failed")
                        stalled_report_count += 1
                        _announce_unwritten_report(uid, str(inc_id), reported)

                    # --- 2b. Chats whose turn was never handed on ---
                    # A worker can die after its chat is marked finished and before it
                    # starts the next question (see _execute_background_chat's end).
                    # A chat that is not in progress has no queued run, unless a run
                    # that does not queue (the incident page's chat) ended in it
                    # meanwhile: a live question renews its turn with each heartbeat,
                    # so a turn that has gone quiet there is a dead worker's.
                    if waiting_chats:
                        cursor.execute(_FINISHED_CHATS_SQL, (uid, waiting_chats, dead_worker_threshold))
                        for (session_id,) in cursor.fetchall():
                            # Not a turn taken or renewed since: a question that has just
                            # claimed the chat may not have reopened it yet, and one still
                            # waiting for a worker renews nothing, so a turn gets as long as
                            # a run that never started does. One chat that cannot
                            # be restarted now does not end the sweep for everyone else.
                            try:
                                text_turns.restart(str(session_id), _NEVER_STARTED_MINUTES * 60)
                            except Exception:
                                logger.exception("[BackgroundChat:Cleanup] Could not start the next waiting "
                                                 "question for session %s", session_id)

                    # --- 3a. Unpublished reservations on analyzed incidents ---
                    # A re-delivered alert can queue (and the drain reserve) an
                    # incident that is already 'analyzed'. Section 3 below only
                    # looks at 'investigating' rows, so a reservation whose worker
                    # died before publishing is requeued here, with the same
                    # reservation checks and stale cutoff. Nothing else about
                    # analyzed incidents is touched.
                    cursor.execute(
                        "UPDATE incidents SET aurora_status = 'queued', rca_queue_reason = 'dispatch_failed', "
                        "rca_queued_at = COALESCE(rca_queued_at, NOW() AT TIME ZONE 'UTC'), rca_dispatched_at = NULL, updated_at = NOW() "
                        "WHERE user_id = %s AND status = 'analyzed' AND updated_at < %s "
                        "AND COALESCE(aurora_status, 'idle') = 'idle' AND rca_celery_task_id IS NULL "
                        "AND rca_run_task_id IS NULL AND rca_queued_request IS NOT NULL",
                        (uid, stale_threshold)
                    )
                    conn.commit()

                    # --- 3. Stuck investigating (RCA done or orphaned, no active session) ---
                    # An incident deliberately waiting for budget (queued) was
                    # never started, so it cannot have been lost: it is skipped here.
                    cursor.execute("""
                        SELECT i.id, i.aurora_status,
                               CASE WHEN i.rca_run_task_id IS NOT NULL THEN i.aurora_chat_session_id END,
                               i.rca_run_task_id,
                               (COALESCE(i.aurora_status, 'idle') = 'idle' AND i.rca_celery_task_id IS NULL
                                AND i.rca_run_task_id IS NULL AND i.rca_queued_request IS NOT NULL) AS unpublished
                        FROM incidents i
                        WHERE i.status = 'investigating' AND i.updated_at < %s AND i.user_id = %s
                          AND COALESCE(i.aurora_status, 'idle') != 'queued'
                          AND NOT EXISTS (
                              SELECT 1 FROM chat_sessions cs
                              WHERE cs.id::text = i.aurora_chat_session_id::text
                                AND cs.status = 'in_progress'
                          )
                    """, (stale_threshold, uid))
                    for row in cursor.fetchall():
                        inc_id, cur_aurora, rca_session_id, rca_run_task_id = row[:4]
                        unpublished = len(row) > 4 and bool(row[4])
                        if cur_aurora in _NOT_YET_INVESTIGATED:
                            continue
                        if unpublished:
                            # Reserved by the alert dispatcher, but the worker that
                            # held the reservation died before publishing the task.
                            # Its request is still on the row: queue it again. The
                            # WHERE repeats the SELECT's test, so a reservation
                            # renewed since then (updated_at moved) is left alone.
                            cursor.execute(
                                "UPDATE incidents SET aurora_status = 'queued', rca_queue_reason = 'dispatch_failed', "
                                "rca_queued_at = COALESCE(rca_queued_at, NOW() AT TIME ZONE 'UTC'), rca_dispatched_at = NULL, updated_at = NOW() "
                                "WHERE id = %s AND status = 'investigating' AND updated_at < %s "
                                "AND COALESCE(aurora_status, 'idle') = 'idle' AND rca_celery_task_id IS NULL "
                                "AND rca_run_task_id IS NULL AND rca_queued_request IS NOT NULL",
                                (inc_id, stale_threshold)
                            )
                            conn.commit()
                            continue
                        # Both UPDATEs repeat the SELECT's tests: the incident was
                        # not queued since (a queued request must not be dropped),
                        # and is still stale (a reservation made since moved
                        # updated_at, and keeps its state).
                        if cur_aurora in ('complete', 'error'):
                            cursor.execute(
                                "UPDATE incidents SET status = 'analyzed', analyzed_at = COALESCE(analyzed_at, NOW()), updated_at = NOW() WHERE id = %s AND status = 'investigating' AND updated_at < %s AND COALESCE(aurora_status, 'idle') != 'queued' RETURNING id",
                                (inc_id, stale_threshold)
                            )
                        else:
                            cursor.execute(
                                "UPDATE incidents SET aurora_status = 'error', status = 'analyzed', analyzed_at = COALESCE(analyzed_at, NOW()), rca_celery_task_id = NULL, updated_at = NOW() WHERE id = %s AND status != 'merged' AND updated_at < %s AND COALESCE(aurora_status, 'idle') != 'queued' RETURNING id",
                                (inc_id, stale_threshold)
                            )
                        cleaned = cursor.fetchone() is not None
                        if cleaned:
                            if cur_aurora not in ('complete', 'error'):
                                _record_rca_error(cursor, str(inc_id), uid)
                            orphaned_count += 1
                        conn.commit()
                        # Only for a row the UPDATE actually failed: one queued or
                        # reserved since the SELECT gets no failure report.
                        if cleaned and cur_aurora not in ('complete', 'error'):
                            _report_or_fail_dead_rca(
                                uid, str(inc_id), rca_session_id,
                                "Investigation became orphaned and was cleaned up", rca_run_task_id,
                            )

                    # --- 4. Stale rca_findings: cascade from any incident already
                    # marked aurora_status='error' (immediate, catches sections 1-3
                    # that just flipped the parent), plus a time-based safety net
                    # for the rare case where the parent itself never got marked. ---
                    cursor.execute(
                        """UPDATE rca_findings rf
                           SET status = 'timeout',
                               completed_at = NOW(),
                               error_message = COALESCE(
                                   rf.error_message,
                                   CASE WHEN i.aurora_status = 'error'
                                        THEN 'parent incident failed'
                                        ELSE 'orphaned: no progress within 35 minutes'
                                   END
                               )
                           FROM incidents i
                           WHERE i.id = rf.incident_id
                             AND rf.status = 'running'
                             AND rf.user_id = %s
                             AND (i.aurora_status = 'error' OR rf.started_at < %s)""",
                        (uid, findings_threshold),
                    )
                    if cursor.rowcount:
                        stale_findings_count += cursor.rowcount
                        conn.commit()

            # --- 5. Stale action runs (per-org, action_runs is RLS-protected) ---
            stale_actions_count = 0
            # Running rows are stamped at worker start. Pending rows are still
            # queued, so they keep the old 35-minute allowance instead of a
            # short investigation limit.
            now = datetime.now(timezone.utc)
            running_before = now - timedelta(seconds=investigation_stale_after_seconds())
            pending_before = now - timedelta(seconds=max(investigation_stale_after_seconds(), 35 * 60))
            with conn.cursor() as cursor:
                cursor.execute("SELECT DISTINCT org_id FROM users WHERE org_id IS NOT NULL")
                org_ids = [r[0] for r in cursor.fetchall()]
                for oid in org_ids:
                    cursor.execute("SET myapp.current_org_id = %s;", (oid,))
                    cursor.execute("""
                        UPDATE action_runs SET status = 'error', completed_at = NOW(),
                               error = 'Stale: background chat did not complete'
                        WHERE (status = 'running' AND started_at < %s)
                           OR (status = 'pending' AND started_at < %s)
                    """, (running_before, pending_before))
                    stale_actions_count += cursor.rowcount
                if stale_actions_count > 0:
                    conn.commit()

            if (cleaned_count or dead_task_count or orphaned_count or stale_actions_count or stale_findings_count
                    or stalled_report_count):
                logger.info("[BackgroundChat:Cleanup] stale=%d dead_tasks=%d orphaned=%d stale_actions=%d "
                            "stale_findings=%d stalled_reports=%d",
                            cleaned_count, dead_task_count, orphaned_count, stale_actions_count,
                            stale_findings_count, stalled_report_count)
            return {"cleaned": cleaned_count, "dead_tasks": dead_task_count, "orphaned": orphaned_count,
                    "stale_actions": stale_actions_count, "stale_findings": stale_findings_count,
                    "stalled_reports": stalled_report_count}

    except Exception as e:
        logger.exception(f"[BackgroundChat:Cleanup] Failed: {e}")
        return {"error": str(e), "cleaned": 0}
