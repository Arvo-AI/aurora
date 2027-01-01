from langgraph.graph.state import CompiledStateGraph
from langgraph.graph import StateGraph
from langgraph.graph import START, END
from chat.backend.agent.utils.safe_memory_saver import SafeMemorySaver
from chat.backend.agent.utils.message_content import extract_text_from_content
from chat.backend.agent.utils.usage_normalizer import normalize_usage
from langchain_core.runnables.config import RunnableConfig
from langchain_core.messages import AIMessageChunk, AIMessage, HumanMessage, SystemMessage
from chat.backend.agent.agent import Agent
from chat.backend.agent.utils.state import JOB_SOURCES, QUESTION_SOURCES, State
import logging
import json
import asyncio
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional
from utils.auth.stateless_auth import set_rls_context
from services.memory.saved_text import MEMORY_TOOLS, saved_input, saved_output, withheld_output
from utils.progress_watch import note_progress
from utils.security.audit_events import emit_block_event
from utils.security.audit_events import emit_redaction_event as _emit_redaction
from utils.security.config import config as _guardrails_config
from utils.security.output_redaction import redact as _redact

logger = logging.getLogger(__name__)

# The new ui_state (one %s), keeping the Slack DM threads already linked to
# this chat. A Slack follow-up links its thread while an earlier run is still
# going, and that run's save must not drop it.
_UI_STATE_KEEPING_DM_THREADS = """(SELECT CASE
    WHEN jsonb_typeof(new.v->'triggerMetadata') = 'object'
     AND jsonb_typeof(chat_sessions.ui_state->'triggerMetadata'->'dm_threads') = 'array'
    THEN jsonb_set(new.v, '{triggerMetadata,dm_threads}', (
        SELECT COALESCE(jsonb_agg(DISTINCT t), '[]'::jsonb)
        FROM jsonb_array_elements(
            chat_sessions.ui_state->'triggerMetadata'->'dm_threads'
            || CASE WHEN jsonb_typeof(new.v->'triggerMetadata'->'dm_threads') = 'array'
                    THEN new.v->'triggerMetadata'->'dm_threads' ELSE '[]'::jsonb END
        ) AS t))
    ELSE new.v END
    FROM (SELECT %s::jsonb AS v) AS new)"""

# Async-safe context variable: holds the pending guardrails check task so
# agentic_tool_flow can await it concurrently with its own setup work.
import contextvars
_guardrail_task_var: contextvars.ContextVar[Optional[asyncio.Task]] = contextvars.ContextVar(
    '_guardrail_task_var', default=None
)

RCA_SUMMARY_PREFIX = "[RCA Investigation Summary"

_USER_MESSAGE_RE = re.compile(r'<user_message>\s*([\s\S]*?)\s*</user_message>')


def _get_input_rail_text(question: Any, message_content: Any) -> str:
    """Return the user-authored text that should be evaluated by input rails."""
    if isinstance(question, str):
        return question
    return extract_text_from_content(message_content)


def _begins_with_saved_question(existing: list, to_append: list) -> bool:
    """Whether the turn's first message is the question that was saved when it was received."""
    return bool(
        to_append
        and existing
        and isinstance(existing[-1], dict)
        and to_append[0].get('sender') == 'user'
        and existing[-1].get('sender') == 'user'
        and (existing[-1].get('text') or '') == (to_append[0].get('text') or '')
    )


def _results_added_this_turn(existing: list, to_append: list) -> tuple:
    """The chat without the results of background runs (late_reply) that were added since this
    turn's question was saved, and those results.

    Such a result is not the question: the turn's messages go above it, so that it never sits
    above the message that started its run. One that was there before the turn began stays put.
    """
    kept, late = list(existing), []
    while kept and isinstance(kept[-1], dict) and kept[-1].get('late_reply'):
        late.insert(0, kept.pop())
    if late and _begins_with_saved_question(kept, to_append):
        return kept, late
    return existing, []


class Workflow:
    def __init__(self, agent: Agent, session_id: str):
        self.agent = agent
        self.memory = SafeMemorySaver()
        self.config = RunnableConfig({"configurable": {"thread_id": session_id}})
        self.app = self.get_compiled_workflow()
        self._last_state = None
        self._ui_state = None  # Store UI state to save with messages
        # Answer text only: background progress also contains thinking and must
        # never be used to recover a saved reply (which can be posted to Slack).
        # main_chatbot's cancellation fallback also consumes this buffer.
        self._stream_text_by_id: dict[str, str] = {}
        self._history_prefix_len: int = 0
        # This turn's capture. Agent.tool_capture_instance is shared across workflows.
        self.tool_capture = None

    async def _wait_for_ongoing_tool_calls(self):
        """Waits briefly for any tool calls that are currently in progress to complete.
        
        MCP tool calls don't set the 'completed' flag via capture_tool_end,
        so we use a short timeout and then force-clear remaining entries.
        """
        tool_capture = getattr(self.agent, 'tool_capture_instance', None)
        if not tool_capture:
            logger.info("No tool capture instance found, cannot wait for tool calls.")
            return

        with tool_capture.lock:
            ongoing_calls = [
                k for k, v in tool_capture.current_tool_calls.items()
                if not v.get('completed')
            ]

        if not ongoing_calls:
            logger.info("No ongoing tool calls detected at the start of wait.")
            return

        logger.info(f"Waiting for {len(ongoing_calls)} tool call(s) to complete: {ongoing_calls}")

        POLL_INTERVAL = 0.5
        MAX_WAIT_TIME = 5
        time_waited = 0

        while time_waited < MAX_WAIT_TIME:
            await asyncio.sleep(POLL_INTERVAL)
            time_waited += POLL_INTERVAL

            with tool_capture.lock:
                still_ongoing = [call_id for call_id in ongoing_calls if call_id in tool_capture.current_tool_calls and not tool_capture.current_tool_calls[call_id].get('completed')]

            if not still_ongoing:
                logger.info(f"All tracked tool calls have completed after {time_waited:.1f}s.")
                return

            logger.debug(f"Still waiting for {len(still_ongoing)} tool call(s): {still_ongoing}")

        with tool_capture.lock:
            for call_id in ongoing_calls:
                if call_id in tool_capture.current_tool_calls:
                    tool_capture.current_tool_calls[call_id]['completed'] = True
                    tool_capture.current_tool_calls[call_id]['completion_time'] = datetime.now(timezone.utc)
        logger.info(f"Timed out after {MAX_WAIT_TIME}s, force-marked {len(ongoing_calls)} tool calls as completed.")

    def _create_workflow(self) -> StateGraph:
        """Create and configure the workflow graph.

        When ORCHESTRATOR_ENABLED=false, returns the existing single-node graph
        unchanged. Default is false. Orchestrator imports are lazy so the inert
        path never pulls in orchestrator deps.
        """
        workflow = StateGraph(State)

        from chat.backend.agent.orchestrator import is_orchestrator_enabled

        if not is_orchestrator_enabled():
            workflow.add_node("agentic_tool_flow", self.agent.agentic_tool_flow)
            workflow.add_edge(START, "agentic_tool_flow")
            workflow.add_edge("agentic_tool_flow", END)
            return workflow

        # Multi-agent graph (only reached when ORCHESTRATOR_ENABLED=true)
        from chat.backend.agent.orchestrator.triage import triage_node, route_triage
        from chat.backend.agent.orchestrator.dispatcher import dispatch_node, dispatch_to_sub_agents
        from chat.backend.agent.orchestrator.sub_agent import sub_agent_node
        from chat.backend.agent.orchestrator.synthesis import synthesis_node, route_after_synthesis

        workflow.add_node("triage", triage_node)
        workflow.add_node("direct_react", self.agent.agentic_tool_flow)
        workflow.add_node("dispatch", dispatch_node)
        workflow.add_node("sub_agent", sub_agent_node)
        workflow.add_node("synthesis", synthesis_node)

        # Only background RCA sessions WITH an rca_context enter the
        # orchestrator. Foreground chats, actions, and follow-up messages
        # (which are background but lack rca_context) use direct_react.
        def _route_start(state) -> str:
            is_bg = getattr(state, "is_background", False)
            rca_ctx = getattr(state, "rca_context", None)
            if isinstance(state, dict):
                is_bg = state.get("is_background", False)
                rca_ctx = state.get("rca_context")
            if (rca_ctx or {}).get("source") in JOB_SOURCES | QUESTION_SOURCES:
                return "direct_react"
            return "triage" if (is_bg and rca_ctx) else "direct_react"

        workflow.add_conditional_edges(
            START, _route_start, {"triage": "triage", "direct_react": "direct_react"}
        )
        workflow.add_conditional_edges(
            "triage",
            route_triage,
            {"direct_react": "direct_react", "dispatch": "dispatch"},
        )
        workflow.add_edge("direct_react", END)
        workflow.add_conditional_edges("dispatch", dispatch_to_sub_agents, ["sub_agent"])
        workflow.add_edge("sub_agent", "synthesis")
        workflow.add_conditional_edges(
            "synthesis",
            route_after_synthesis,
            {"dispatch": "dispatch", "end": END},
        )
        return workflow

    def get_compiled_workflow(self) -> CompiledStateGraph:
        """Compile the workflow graph"""
        return self._create_workflow().compile(checkpointer=self.memory)

    def _get_state_attr(self, state, attr_name, default=None):
        """Helper method to access state attributes consistently."""
        if hasattr(state, 'get'):
            return state.get(attr_name, default)
        return getattr(state, attr_name, default)

    def _set_state_attr(self, state, attr_name, value):
        """Helper method to set state attributes consistently."""
        if hasattr(state, 'get'):
            state[attr_name] = value
        else:
            setattr(state, attr_name, value)

    def _scan_for_placeholders(self, messages) -> bool:
        """Detect placeholder tokens in AI messages to trigger follow-up guidance."""
        if not messages:
            return False

        placeholder_tokens = [
            "<project", "project-id", "your-project", "replace", "todo", "subscription id", "subscription-id", "account id",
        ]

        def _content_to_text(content) -> str:
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                collected = []
                for block in content:
                    if isinstance(block, dict) and block.get('type') == 'text':
                        collected.append(str(block.get('text', '')))
                    else:
                        collected.append(str(block))
                return " ".join(collected)
            return str(content or "")

        for msg in messages:
            if isinstance(msg, AIMessage):
                text = _content_to_text(getattr(msg, 'content', ''))
                lowered = text.lower()
                if any(token in lowered for token in placeholder_tokens):
                    return True
        return False

    def _extract_last_tool_failure(self, messages) -> Optional[dict]:
        """Find the most recent tool call that failed and return summary metadata."""
        if not messages:
            return None

        last_failure = None

        for msg in messages:
            from langchain_core.messages import ToolMessage

            if isinstance(msg, ToolMessage):
                try:
                    import json as _json
                    payload = _json.loads(getattr(msg, 'content', '{}'))
                except Exception:
                    payload = {}

                # Only an object carries failure metadata. A tool's output can be
                # any JSON: a list (MCP responses), or a bare number or string
                # (a command that prints "0").
                if not isinstance(payload, dict):
                    continue

                status = payload.get('status') or payload.get('success')
                if status in (False, 'failed', 'error'):
                    last_failure = {
                        'tool_name': payload.get('tool_name') or getattr(msg, 'name', None),
                        'message': payload.get('message') or payload.get('error') or str(payload),
                        'command': payload.get('final_command') or payload.get('command') or '',
                    }

        return last_failure

    def _handle_legacy_session_migration(self, input_state, LLMContextManager):
        """Handle migration of legacy sessions."""
        try:
            from utils.db.connection_pool import db_pool
            with db_pool.get_user_connection() as conn:
                cursor = conn.cursor()
                if not set_rls_context(cursor, conn, input_state.user_id, log_prefix="[Workflow:LegacyMigration]"):
                    return False
                cursor.execute("""
                    SELECT messages FROM chat_sessions 
                    WHERE id = %s AND is_active = true
                """, (input_state.session_id,))
                
                result = cursor.fetchone()
                if result and result[0]:
                    ui_messages = result[0] if isinstance(result[0], list) else json.loads(result[0])
                    if ui_messages:
                        logger.debug(f"[WORKFLOW FINAL] Migrating legacy session")
                        LLMContextManager.migrate_legacy_session(
                            input_state.session_id, 
                            input_state.user_id, 
                            ui_messages
                        )
                        return True
        except Exception as e:
            logger.warning(f"Failed to migrate legacy session {input_state.session_id}: {e}")
        return False

    def _process_tool_calls_from_chunk(self, msg_chunk, tool_capture):
        """Process tool calls from a message chunk and capture them."""
        if not tool_capture:
            return

        # LangChain puts tool calls in two places:
        # 1. msg.tool_calls — normalized LangChain format [{name, args, id, type}]
        # 2. msg.additional_kwargs['tool_calls'] — raw OpenAI format [{id, function: {name, arguments}}]
        # Try LangChain-native format first (more reliable), fall back to additional_kwargs
        lc_tool_calls = getattr(msg_chunk, 'tool_calls', None) or []
        raw_tool_calls = getattr(msg_chunk, 'additional_kwargs', {}).get('tool_calls', [])

        if lc_tool_calls:
            run_id = getattr(msg_chunk, 'id', None)
            if not run_id:
                logger.warning("WORKFLOW: AIMessage with tool calls has no ID, cannot track properly")
                return

            logger.debug(f" WORKFLOW: Capturing {len(lc_tool_calls)} tool calls (lc format) for run ID: {run_id}")
            for i, tc in enumerate(lc_tool_calls):
                tool_name = tc.get('name', 'unknown') if isinstance(tc, dict) else getattr(tc, 'name', 'unknown')
                tool_input = tc.get('args', {}) if isinstance(tc, dict) else getattr(tc, 'args', {})
                tool_call_id = tc.get('id', f"{run_id}_{i}") if isinstance(tc, dict) else getattr(tc, 'id', f"{run_id}_{i}")
                self._register_tool_call(tool_capture, tool_name, tool_input, tool_call_id, run_id)

        elif raw_tool_calls:
            run_id = getattr(msg_chunk, 'id', None)
            if not run_id:
                logger.warning("WORKFLOW: AIMessage chunk with tool calls has no ID, cannot track properly")
                return

            logger.debug(f" WORKFLOW: Capturing {len(raw_tool_calls)} tool calls (raw format) for run ID: {run_id}")
            for i, tool_call in enumerate(raw_tool_calls):
                tool_name = tool_call.get('function', {}).get('name', 'unknown')
                tool_args = tool_call.get('function', {}).get('arguments', '{}')
                tool_call_id = tool_call.get('id', f"{run_id}_{i}")
                try:
                    tool_input = json.loads(tool_args) if isinstance(tool_args, str) else tool_args
                except Exception:
                    tool_input = tool_args
                self._register_tool_call(tool_capture, tool_name, tool_input, tool_call_id, run_id)

    def _register_tool_call(self, tool_capture, tool_name, tool_input, tool_call_id, run_id):
        """Register a single tool call in the capture system and write execution_step."""
        if tool_call_id is None:
            return

        logger.debug(f"WORKFLOW: Capturing tool call: '{tool_name}' with tool_call_id={tool_call_id}, run_id={run_id}")

        def _is_meaningful(value):
            if isinstance(value, dict):
                return bool(value)
            if isinstance(value, str):
                return bool(value.strip())
            return value is not None

        meaningful_input = _is_meaningful(tool_input)

        with tool_capture.lock:
            existing_call = tool_capture.current_tool_calls.get(tool_call_id)

            if existing_call:
                existing_call.setdefault("tool_name", tool_name)
                existing_call.setdefault("call_id", tool_call_id)
                existing_call.setdefault("run_id", run_id)
                existing_call.setdefault("start_time", datetime.now(timezone.utc))

                if meaningful_input:
                    existing_call["input"] = tool_input
                    existing_call["signature"] = self._build_tool_signature(tool_name, tool_input)
                return

        # Release the lock before calling capture_tool_start which acquires it internally.
        # threading.Lock is not reentrant so holding it here would deadlock.
        canonical_call_id = tool_capture.capture_tool_start(
            tool_name, tool_input, tool_call_id=tool_call_id
        )
        with tool_capture.lock:
            entry = tool_capture.current_tool_calls.get(canonical_call_id)
            if entry:
                entry["run_id"] = run_id

    def _merge_tool_call_args(self, existing_args, new_args):
        """Merge tool call arguments intelligently."""
        if isinstance(existing_args, dict) and isinstance(new_args, dict):
            return {**existing_args, **new_args}
        elif isinstance(existing_args, str) and isinstance(new_args, str):
            return existing_args + new_args
        elif isinstance(existing_args, str) and isinstance(new_args, dict):
            return new_args  # Dict is more complete
        elif isinstance(existing_args, dict) and isinstance(new_args, str):
            if not existing_args:  # Empty dict
                return new_args
            return existing_args  # Keep existing dict
        else:
            return str(existing_args) + str(new_args)

    def _build_tool_signature(self, tool_name: str, tool_input: Any) -> str:
        """Create a stable signature for matching tool executions."""
        try:
            if isinstance(tool_input, dict):
                # Remove None values to avoid signature churn and ensure deterministic ordering
                filtered = {k: v for k, v in tool_input.items() if v is not None}
                serialized = json.dumps(filtered, sort_keys=True)
            else:
                serialized = str(tool_input)
        except (TypeError, ValueError):
            serialized = str(tool_input)
        return f"{tool_name}_{serialized}"

    def _process_tool_calls_for_chunk(self, msg, builder):
        """Process tool calls from a message chunk and update the builder."""
        # Handle tool_calls from the primary attribute
        if getattr(msg, 'tool_calls', None):
            self._process_tool_calls_source(msg.tool_calls, builder, "primary")
        
        # Handle tool_calls from additional_kwargs for backward compatibility
        if hasattr(msg, 'additional_kwargs') and msg.additional_kwargs.get('tool_calls'):
            self._process_tool_calls_source(msg.additional_kwargs['tool_calls'], builder, "additional_kwargs")

    def _process_tool_calls_source(self, tool_calls, builder, source_name):
        """Process tool calls from a specific source (primary or additional_kwargs)."""
        for incoming_tc in tool_calls:
            tc_index = incoming_tc.get('index', 0)
            tc_id = incoming_tc.get('id')
            
            # Extract function info (handle both direct and function wrapper formats)
            if 'function' in incoming_tc:
                function_info = incoming_tc.get('function', {})
                tc_name = function_info.get('name')
                tc_args = function_info.get('arguments', '')
            else:
                tc_name = incoming_tc.get('name')
                tc_args = incoming_tc.get('args', '')
            
            # Find existing tool call with same index or create new one
            existing_tc = None
            for existing in builder["tool_calls"]:
                if existing.get('index') == tc_index:
                    existing_tc = existing
                    break
            
            if existing_tc:
                # Accumulate arguments for streaming tool calls
                existing_args = existing_tc.get('args', '')
                existing_tc['args'] = self._merge_tool_call_args(existing_args, tc_args)
                
                # Update other fields if they become available
                if tc_id and not existing_tc.get('id'):
                    existing_tc['id'] = tc_id
                if tc_name and not existing_tc.get('name'):
                    existing_tc['name'] = tc_name
                elif tc_name and existing_tc.get('name'):
                    # Handle case where tool name might also be streamed
                    existing_name = existing_tc.get('name', '')
                    if not existing_name.endswith(tc_name):
                        existing_tc['name'] = existing_name + tc_name
            else:
                # Create new tool call entry
                # Use the tool call's own ID (tc_id), NOT the message builder's ID
                # Using builder["id"] creates duplicates with different IDs for the same tool call
                builder["tool_calls"].append({
                    'index': tc_index,
                    'id': tc_id,  # Use tool call's ID, not message ID
                    'name': tc_name,
                    'args': tc_args,
                    'type': incoming_tc.get('type', 'function'),
                })

    def _clean_tool_calls(self, tool_calls):
        """Clean and deduplicate tool calls."""
        # Step 1: de-duplicate tool calls by ID
        deduped_by_id = {}
        # helper to test empty args
        def _is_empty(v):
            return v in ("{}", "", None) or (isinstance(v, dict) and not v)

        for tc in tool_calls:
            tc_id_key = tc.get("id") or f"idx_{tc.get('index', 0)}"
            if tc_id_key in deduped_by_id:
                prev = deduped_by_id[tc_id_key]
                prev_args = prev.get("args")
                new_args = tc.get("args")
                # If both have a command and they differ, keep the original (prev) intact
                try:
                    if (
                        isinstance(prev_args, dict)
                        and isinstance(new_args, dict)
                        and "command" in prev_args
                        and "command" in new_args
                        and prev_args["command"] != new_args["command"]
                    ):
                        # Do not overwrite; keep prev_args
                        pass
                    else:
                        prev["args"] = self._merge_tool_call_args(prev_args, new_args)
                except Exception:
                    # Fallback to safe merge if any unexpected structure
                    prev["args"] = self._merge_tool_call_args(prev_args, new_args)
                
                # Merge other simple fields
                for key in ["confirmation_id", "status", "name", "type"]:
                    if not prev.get(key) and tc.get(key):
                        prev[key] = tc[key]
                
                deduped_by_id[tc_id_key] = prev
            else:
                deduped_by_id[tc_id_key] = tc
        
        # Step 2: merge records that share the same index
        index_map = {}
        for key, tc in list(deduped_by_id.items()):
            idx = tc.get('index', 0)
            if idx in index_map:
                primary = index_map[idx]
                
                # If both records have IDs and they differ, treat them as separate parallel calls
                primary_id = primary.get('id')
                current_id = tc.get('id')

                # Heuristic: If we have two IDs but one is a placeholder like "tool_0_*" and
                # the other is the real run_id (starts with "run-"), treat them as the SAME
                # tool call and use the run_id as the canonical ID. This avoids keeping both
                # entries and later losing the more useful run_id.
                if primary_id and current_id and primary_id != current_id:
                    placeholder_ids = [pid for pid in (primary_id, current_id) if pid.startswith('tool_')]
                    run_ids = [rid for rid in (primary_id, current_id) if rid.startswith('run-')]

                    if placeholder_ids and run_ids:
                        # Prefer the record that has the run_id as the canonical entry
                        preferred_id = run_ids[0]
                        if primary_id.startswith('tool_'):
                            # Swap so that primary becomes the run_id record
                            primary, tc = tc, primary
                            index_map[idx] = primary
                            deduped_by_id[preferred_id] = primary
                            # Remove the placeholder key if it exists in deduped_by_id
                            if primary_id in deduped_by_id:
                                deduped_by_id.pop(primary_id, None)
                        # After ensuring primary holds the run_id record, merge as usual
                    else:
                        # Different real IDs -> treat as parallel calls
                        continue
                
                # Prefer record that has a real id when one is missing
                if primary_id is None and current_id:
                    primary, tc = tc, primary
                    index_map[idx] = primary
                    deduped_by_id[key] = primary
                
                # Merge args
                p_args = primary.get('args')
                t_args = tc.get('args')
                if _is_empty(p_args) and not _is_empty(t_args):
                    primary['args'] = t_args
                else:
                    primary['args'] = self._merge_tool_calls_args(p_args, t_args)
                
                # Merge other meta fields
                for meta_key in ['confirmation_id', 'status', 'timestamp', 'name', 'type']:
                    if not primary.get(meta_key) and tc.get(meta_key):
                        primary[meta_key] = tc[meta_key]
                
                # Drop duplicate entry if it's idx_x
                if key.startswith('idx_'):
                    deduped_by_id.pop(key, None)
            else:
                index_map[idx] = tc
        
        # Clean and format final tool calls
        cleaned_tool_calls = []
        for tc in deduped_by_id.values():
            args = tc.get('args')
            
            # AIMessage requires args to be a dict, not a string
            # Parse args if it's a string that looks like JSON
            if isinstance(args, str):
                args_stripped = args.strip()
                
                # VALIDATION: Reject malformed args that contain tool output or internal data
                # These are signs of corrupted tool call data and should not be wrapped
                suspicious_patterns = ['"user_id":', '"session_id":', '"resource_id":', '"auth_method":']
                is_suspicious = any(pattern in args_stripped for pattern in suspicious_patterns)
                
                if is_suspicious:
                    # This looks like tool OUTPUT or internal metadata, not valid tool call args
                    # Extract just the JSON object if it exists, otherwise use empty dict
                    logger.warning("Detected malformed tool_call args with internal data (%d characters), attempting to clean", len(args_stripped))
                    
                    # Try to extract the first valid JSON object before the suspicious data
                    try:
                        # Find the first complete JSON object
                        brace_count = 0
                        json_end = -1
                        for i, char in enumerate(args_stripped):
                            if char == '{':
                                brace_count += 1
                            elif char == '}':
                                brace_count -= 1
                                if brace_count == 0:
                                    json_end = i + 1
                                    break
                        
                        if json_end > 0:
                            clean_json = args_stripped[:json_end]
                            args = json.loads(clean_json)
                            logger.info(f"Successfully extracted clean JSON from malformed args")
                        else:
                            # Can't extract valid JSON, use empty dict
                            logger.error(f"Cannot extract valid JSON from malformed args, using empty dict")
                            args = {}
                    except (json.JSONDecodeError, Exception) as e:
                        logger.exception(f"Failed to clean malformed args: {e}, using empty dict")
                        args = {}
                
                elif args_stripped.startswith('{') and args_stripped.endswith('}'):
                    try:
                        # Try to parse as JSON (strip whitespace first)
                        args = json.loads(args_stripped)
                    except json.JSONDecodeError:
                        # If JSON parsing fails and it's not suspicious, treat as raw content
                        # This handles cases where args contains non-JSON content (e.g., terraform HCL for iac_tool write actions)
                        logger.warning("Failed to parse tool_call args as JSON for non-suspicious content (%d characters)", len(args_stripped))
                        args = {"content": args_stripped}
                else:
                    # Non-JSON string, wrap it appropriately based on context
                    if len(args_stripped) > 0:
                        args = {"value": args_stripped}
                    else:
                        args = {}
            elif args is None or args == "":
                # Empty args should be an empty dict
                args = {}
            
            # Heuristic: if provider is gcp and command lacks 'gcloud', prefix it
            if isinstance(args, dict) and args.get('provider') == 'gcp':
                cmd = args.get('command')
                if isinstance(cmd, str) and not cmd.strip().startswith('gcloud'):
                    args['command'] = f"gcloud {cmd.strip()}"
            
            # Final validation: Ensure args is always a dict for AIMessage compatibility
            if not isinstance(args, dict):
                logger.error(f"Tool call args is not a dict after cleanup: {type(args)}, forcing empty dict")
                args = {}
            
            cleaned_tc = {
                'id': tc.get('id'),
                'name': tc.get('name'),
                'args': args,
                'type': tc.get('type', 'function')
            }
            # Remove None values
            cleaned_tc = {k: v for k, v in cleaned_tc.items() if v is not None}
            cleaned_tool_calls.append(cleaned_tc)
        
        return cleaned_tool_calls

    def _merge_tool_calls_args(self, prev_args, new_args):
        """Merge tool call arguments with type-aware logic."""
        def _is_empty(v):
            return v in ("{}", "", None) or (isinstance(v, dict) and not v)
        
        if _is_empty(prev_args) and not _is_empty(new_args):
            return new_args
        elif not _is_empty(prev_args) and _is_empty(new_args):
            return prev_args
        elif isinstance(prev_args, dict) and isinstance(new_args, dict):
            return {**prev_args, **new_args}
        elif isinstance(prev_args, str) and isinstance(new_args, str):
            return new_args if len(new_args) > len(prev_args) else prev_args
        else:
            return new_args if isinstance(new_args, dict) else prev_args

    def _create_ai_message_from_builder(self, builder, cleaned_tool_calls):
        """Create an AIMessage from a chunk builder."""
        return AIMessage(
            content=builder["content"],
            additional_kwargs=builder["additional_kwargs"],
            response_metadata=builder["response_metadata"],
            id=builder["id"],
            tool_calls=cleaned_tool_calls,
        )

    def _deduplicate_messages(self, consolidated_messages):
        """Remove duplicate messages while properly handling parallel tool calls."""
        final_messages = []
        seen_ai_messages = {}
        seen_ai_content = set()
        seen_tool_messages = {}
        seen_other_messages = set()
        
        for msg in consolidated_messages:
            msg_type = type(msg).__name__
            msg_id = getattr(msg, 'id', None)
            
            if 'AI' in msg_type:
                has_content = getattr(msg, 'content', None)
                has_tool_calls = getattr(msg, 'tool_calls', None)
                
                # Skip if we've seen this exact ID before
                if msg_id and msg_id in seen_ai_messages:
                    logger.debug(f"CONSOLIDATION: Skipping duplicate AI message with ID: {msg_id}")
                    continue
                
                # Handle AI messages with tool calls
                if has_tool_calls:
                    current_ids = {tc.get('id', '') for tc in has_tool_calls}
                    
                    # Check for overlapping tool call IDs and replace older messages
                    for seen_msg in seen_ai_messages.values():
                        seen_tool_calls = getattr(seen_msg, 'tool_calls', None)
                        if seen_tool_calls:
                            seen_ids = {tc.get('id', '') for tc in seen_tool_calls}
                            if seen_ids & current_ids:
                                seen_msg_id = getattr(seen_msg, 'id', None)
                                if seen_msg_id in seen_ai_messages:
                                    final_messages[:] = [m for m in final_messages if getattr(m, 'id', None) != seen_msg_id]
                                    del seen_ai_messages[seen_msg_id]
                                break
                
                # Handle AI messages with content but no tool calls
                elif has_content and not has_tool_calls:
                    content_signature = str(has_content).strip()
                    if content_signature in seen_ai_content:
                        logger.debug("CONSOLIDATION: Skipping duplicate AI response content (%d characters)", len(content_signature))
                        continue
                    seen_ai_content.add(content_signature)
                
                # Keep AI messages that have content OR tool calls
                if has_content or has_tool_calls:
                    final_messages.append(msg)
                    if msg_id:
                        seen_ai_messages[msg_id] = msg
                    logger.debug(f"CONSOLIDATION: Kept AI message (ID: {msg_id}) with content={bool(has_content)}, tool_calls={bool(has_tool_calls)}")
                    
            elif 'Tool' in msg_type:
                # Handle tool messages
                tool_call_id = getattr(msg, 'tool_call_id', None)
                command = None
                try:
                    content = json.loads(getattr(msg, 'content', '{}'))
                    command = content.get('final_command')
                except (json.JSONDecodeError, AttributeError):
                    pass

                unique_key = command if command else getattr(msg, 'id', None)
                tool_signature = (tool_call_id, unique_key)
                
                # DEBUG: Log message details during dedup
                logger.info(f"DEDUP PROCESSING: ToolMessage with tool_call_id={tool_call_id}, command={command[:50] if command else 'None'}")

                if tool_call_id and unique_key and tool_signature in seen_tool_messages:
                    logger.info(f"DEDUP SKIP: Duplicate found for {tool_call_id}")
                    continue
                
                final_messages.append(msg)
                if tool_call_id and unique_key:
                    seen_tool_messages[tool_signature] = msg
                    logger.info(f"DEDUP ADDED: Stored {tool_call_id} in seen_tool_messages")
                    
            else:
                # By text, "still ok?" and "Yes." twice are two questions and two answers.
                if msg_type == "HumanMessage" and (getattr(self, "_trigger_metadata", None) or {}).get("source") == "text":
                    seen_ai_content.clear()
                    seen_other_messages.clear()
                # Handle other message types
                msg_content = str(getattr(msg, 'content', ''))
                msg_signature = f"{msg_type}:{msg_content}"
                if hasattr(msg, 'additional_kwargs') and isinstance(msg.additional_kwargs, dict):
                    timestamp = msg.additional_kwargs.get('timestamp', '')
                    if timestamp:
                        msg_signature = f"{msg_type}:{msg_content}:{timestamp}"
                
                if msg_signature in seen_other_messages:
                    logger.debug(f"CONSOLIDATION: Skipping duplicate {msg_type} message")
                    continue
                
                final_messages.append(msg)
                seen_other_messages.add(msg_signature)
        
        return final_messages

    @staticmethod
    def _get_rca_context_for_session(session_id: str, user_id: str) -> Optional[dict]:
        """Check if this session is linked to an incident and return its RCA context.

        Returns a dict with summary/alert metadata or None if not an RCA session.
        We do a single JOIN query rather than importing _get_incident_data from
        chat.background.task (which is a private helper for notifications and would
        create a dependency from the agent layer into the background task layer).
        """
        from utils.db.connection_pool import db_pool
        try:
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cursor:
                    if not set_rls_context(cursor, conn, user_id, log_prefix="[Workflow:RCAContext]"):
                        return None
                    cursor.execute(
                        """SELECT i.aurora_summary, i.alert_title, i.severity, i.alert_service,
                                  i.aurora_status, i.source_type, cs.messages
                           FROM chat_sessions cs
                           JOIN incidents i ON i.id = cs.incident_id
                           WHERE cs.id = %s AND cs.incident_id IS NOT NULL""",
                        (session_id,),
                    )
                    row = cursor.fetchone()
                    if row:
                        return {
                            "summary": row[0],
                            "alert_title": row[1],
                            "severity": row[2],
                            "service": row[3],
                            "aurora_status": row[4],
                            "source_type": row[5],
                            "ui_messages": row[6],
                        }
        except Exception as e:
            logger.exception(f"[RCA-Context] Failed to fetch RCA context for session {session_id}: {e}")
        return None

    @staticmethod
    def _compress_rca_context(
        existing_context: list,
        rca_info: dict,
        recent_tail_size: int = 8,
    ) -> list:
        """Replace full RCA llm_context_history with a compressed representation.

        All RCA follow-ups (background Jira pass AND interactive user messages)
        flow through here. Context sources, in priority order:
          1. incidents.aurora_summary  (best — generated after RCA completes)
          2. Last substantial bot message from chat_sessions.messages (UI field)
          3. Last AIMessage from llm_context_history (least reliable — often sparse)

        Returns a list of LangChain messages:
          1. The original user prompt (first HumanMessage)
          2. A synthetic AIMessage containing the RCA summary
          3. The last `recent_tail_size` messages for conversational continuity
        """
        from langchain_core.messages import HumanMessage, AIMessage

        alert_title = rca_info.get("alert_title") or "Unknown Alert"
        severity = rca_info.get("severity") or "unknown"
        service = rca_info.get("service") or "unknown"
        source_type = rca_info.get("source_type") or "unknown"

        # --- Resolve the best available summary text ---
        summary_text = rca_info.get("summary") or ""
        summary_source = "aurora_summary" if summary_text else None

        if not summary_text:
            # Fallback: extract last substantial bot response from UI messages
            ui_messages = rca_info.get("ui_messages") or []
            if isinstance(ui_messages, str):
                import json as _json
                try:
                    ui_messages = _json.loads(ui_messages)
                except Exception:
                    ui_messages = []

            for msg in reversed(ui_messages):
                if isinstance(msg, dict) and msg.get("sender") in ("bot", "assistant"):
                    text = msg.get("text") or msg.get("content") or ""
                    if len(text) > 200:
                        summary_text = text
                        summary_source = "ui_messages"
                        break

        if not summary_text:
            # Last resort: pull from llm_context_history
            for msg in reversed(existing_context):
                if isinstance(msg, AIMessage):
                    content = msg.content if isinstance(msg.content, str) else str(msg.content)
                    if len(content) > 100:
                        summary_text = content
                        summary_source = "llm_context_history"
                        break

        # If no summary could be found from any source, skip compression entirely.
        # This happens during the initial RCA pass (no investigation has run yet).
        if not summary_text:
            logger.info(f"[RCA-Context] No summary content available — skipping compression")
            return None

        # 1. Find the original prompt (first HumanMessage)
        original_prompt = None
        for msg in existing_context:
            if isinstance(msg, HumanMessage):
                original_prompt = msg
                break

        # 2. Build the compressed summary message
        compressed_summary = (
            f"[RCA Investigation Summary — {source_type.title()} Alert]\n"
            f"Alert: {alert_title}\n"
            f"Service: {service} | Severity: {severity}\n\n"
            f"{summary_text}\n\n"
            f"[End of RCA summary. The full investigation above was conducted automatically. "
            f"You may now continue the conversation with full knowledge of these findings.]"
        )
        summary_msg = AIMessage(content=compressed_summary)

        # 3. Take the recent tail (last N messages for conversational flow),
        #    excluding any previously injected synthetic RCA summaries to avoid duplication.
        synthetic_prefix = RCA_SUMMARY_PREFIX
        tail_source = [
            msg for msg in existing_context
            if not (
                isinstance(msg, AIMessage)
                and isinstance(getattr(msg, "content", None), str)
                and msg.content.startswith(synthetic_prefix)
            )
        ]
        recent_tail = tail_source[-recent_tail_size:] if len(tail_source) > recent_tail_size else tail_source

        # 4. Assemble: original prompt + summary + recent tail (deduplicated)
        compressed = []
        if original_prompt:
            compressed.append(original_prompt)
        compressed.append(summary_msg)

        for msg in recent_tail:
            if msg is original_prompt:
                continue
            compressed.append(msg)

        logger.info(
            f"[RCA-Context] Compressed {len(existing_context)} messages to {len(compressed)} "
            f"(source={summary_source}, summary_len={len(summary_text)}, tail={len(recent_tail)})"
        )
        return compressed

    async def stream(self, input_state: State):
        """Stream the workflow with enhanced tool interaction capture"""
        # Import here to avoid circular dependency
        from chat.backend.agent.utils.llm_context_manager import LLMContextManager
        from chat.backend.agent.utils.chat_context_manager import ChatContextManager
        from chat.backend.agent.utils.tool_context_capture import ToolContextCapture

        # Snapshot before any history is prepended; used to slice out this
        # turn's new messages for the append-only UI save.
        new_turn_input_count = len(input_state.messages)

        # Reset per-turn; recovers streamed AI text on cancellation when
        # LangGraph hasn't committed the final AIMessage to state yet.
        self._stream_text_by_id.clear()

        # Initialize tool context capture for this session
        tool_capture = None
        if input_state.session_id and input_state.user_id:
            tool_capture = ToolContextCapture(
                input_state.session_id, input_state.user_id,
                incident_id=getattr(input_state, 'incident_id', None),
                org_id=getattr(input_state, 'org_id', None),
            )
            self.agent.set_tool_capture(tool_capture)

            # Set workflow context for tools to access during confirmation
            from chat.backend.agent.tools.cloud_tools import _set_ctx
            _set_ctx("workflow", self)

        # Slack progress reads this object, not the Agent slot a concurrent turn can replace
        self.tool_capture = tool_capture
        
        # A continuation resumes an investigation that was interrupted, whose
        # context was never saved: what it checked is rebuilt from the tool
        # calls recorded as they ran, and goes in front of the continuation
        # prompt (which carries the partial report) in the same message.
        continuing = getattr(input_state, "trigger_source", None) == "continue_investigation"
        if continuing and input_state.incident_id and input_state.user_id:
            from chat.background.continuation import evidence_from_execution_steps, with_recorded_evidence

            evidence = evidence_from_execution_steps(input_state.incident_id, input_state.user_id)
            if evidence:
                for index in range(len(input_state.messages) - 1, -1, -1):
                    message = input_state.messages[index]
                    if isinstance(message, HumanMessage) and isinstance(message.content, str):
                        input_state.messages[index] = HumanMessage(
                            content=with_recorded_evidence(message.content, evidence),
                            additional_kwargs=message.additional_kwargs,
                        )
                        break
            logger.info(
                "[RCA-Context] Continuing incident %s with %s",
                input_state.incident_id,
                "the evidence recorded by its earlier runs" if evidence else "no recorded evidence",
            )
        # Load existing context if session_id is provided
        elif input_state.session_id and input_state.user_id:
            import time as _time
            _ctx_start = _time.perf_counter()
            existing_context = LLMContextManager.load_context_history(
                input_state.session_id,
                input_state.user_id
            )
            _ctx_ms = (_time.perf_counter() - _ctx_start) * 1000.0
            logger.info(f"Context load took {_ctx_ms:.1f} ms for session {input_state.session_id}")

            if existing_context:
                rca_info = self._get_rca_context_for_session(
                    input_state.session_id, input_state.user_id
                )
                compressed = self._compress_rca_context(existing_context, rca_info) if rca_info else None

                if compressed:
                    combined_messages = []
                    combined_messages.extend(compressed)
                    combined_messages.extend(input_state.messages)
                    input_state.messages = combined_messages
                    logger.info(
                        f"[RCA-Context] Using compressed context for session {input_state.session_id}: "
                        f"{len(existing_context)} raw → {len(compressed)} compressed + {len(input_state.messages) - len(compressed)} new"
                    )
                else:
                    combined_messages = []
                    combined_messages.extend(existing_context)
                    combined_messages.extend(input_state.messages)
                    input_state.messages = combined_messages
                    logger.info(f"Loaded {len(existing_context)} existing messages for session {input_state.session_id}, total messages: {len(input_state.messages)}")
                
                # Handle attachments
                original_attachments = getattr(input_state, 'attachments', None)
                previous_attachments = None
                for msg in existing_context:
                    if hasattr(msg, 'attachments') and msg.attachments:
                        previous_attachments = msg.attachments
                        break
                
                if not original_attachments and previous_attachments:
                    input_state.attachments = previous_attachments
                    logger.info(f"Carried forward {len(previous_attachments)} attachments from previous context")
            else:
                # llm_context_history is empty — check if this is an RCA session
                # where we can still inject context from the incident summary / UI messages.
                rca_info = self._get_rca_context_for_session(
                    input_state.session_id, input_state.user_id
                )
                compressed = self._compress_rca_context([], rca_info) if rca_info else None
                if compressed:
                    # Convert any AIMessage to SystemMessage so it doesn't
                    # appear before the user's HumanMessage in the sequence.
                    sys_compressed = [
                        SystemMessage(content=m.content) if isinstance(m, AIMessage) else m
                        for m in compressed
                    ]
                    new_count = len(input_state.messages)
                    input_state.messages = sys_compressed + input_state.messages
                    logger.info(
                        f"[RCA-Context] Injected RCA context into empty session {input_state.session_id}: "
                        f"{len(sys_compressed)} context msgs + {new_count} new"
                    )
                else:
                    # Not an RCA session or no summary available yet — try legacy migration
                    if self._handle_legacy_session_migration(input_state, LLMContextManager):
                        existing_context = LLMContextManager.load_context_history(
                            input_state.session_id, 
                            input_state.user_id
                        )
                        if existing_context:
                            combined_messages = []
                            combined_messages.extend(existing_context)
                            combined_messages.extend(input_state.messages)
                            input_state.messages = combined_messages
                            logger.info(f"Migrated and loaded {len(existing_context)} messages for legacy session {input_state.session_id}")
        
        # Number of history messages prepended above; anything after this index
        # in _last_state.messages belongs to this turn.
        history_prefix_len = len(self._deduplicate_messages(input_state.messages[:-new_turn_input_count or None]))
        self._history_prefix_len = history_prefix_len

        # --- Input rail: fire check concurrently with persistence + LangGraph setup ---
        from guardrails.input_rail import check_input
        last_msg = input_state.messages[-1] if input_state.messages else None
        msg_text: Optional[str] = None
        is_scaffold = False

        if last_msg and hasattr(last_msg, "type") and last_msg.type == "human":
            # Skip persistence for scaffold messages (background prompts, not user input)
            is_scaffold = getattr(last_msg, 'additional_kwargs', {}).get('is_rca_scaffold', False)

            # RCA chat turns may prepend internal routing instructions to the
            # HumanMessage so the agent calls trigger_rca. Guardrails and chat
            # persistence should evaluate the user's original text only.
            msg_text = _get_input_rail_text(
                getattr(input_state, "question", None),
                last_msg.content,
            )
            # Skip guardrails for PR change-gating reviews (PR title/body is GitHub API
            # data, not user input to Aurora). Otherwise fire concurrently — the result
            # is awaited in agent.py (agentic_tool_flow) right before the LLM call.
            is_pr_review = getattr(input_state, "is_pr_review", False)
            if msg_text and not is_pr_review:
                _guardrail_task_var.set(asyncio.create_task(check_input(msg_text)))

            if input_state.session_id and input_state.user_id and not is_scaffold:
                from chat.backend.agent.utils.immediate_save_handler import handle_immediate_save
                handle_immediate_save(input_state.session_id, input_state.user_id, msg_text or last_msg.content)

        # Log initial state
        logger.info(f"Starting workflow with session_id={input_state.session_id}, user_id={input_state.user_id}")
        
        # Stream the workflow using astream_events for token-level streaming
        import time as _time
        _t0_first = _time.perf_counter()
        _first_event = True
        _token_count = 0
        _event_count = 0
        _model_turn_tokens = 0  # Tokens yielded in current model turn
        _model_turn_start: float | None = None  # Start time of current model turn

        # Session-level usage accumulator
        _session_usage = {
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "total_cost": 0.0,
            "request_count": 0,
        }
        _USAGE_UPDATE_INTERVAL = 3  # Yield usage_update every N output chunks

        try:
            async for event in self.app.astream_events(input_state, self.config, version="v2"):
                _event_count += 1
                # Any event (model chunk, tool start or end) is progress for the
                # stall watchdog. In memory only; a no-op outside a background run.
                note_progress()
                event_type = event.get("event")
                event_name = event.get("name", "")
                
                if _first_event:
                    _first_event = False
                    _t_first_ms = (_time.perf_counter() - _t0_first) * 1000.0
                    logger.info(f"Time to first stream event: {_t_first_ms:.1f} ms")
                
                # Log first few events for debugging
                if _event_count <= 5:
                    logger.info(f"[WORKFLOW STREAM] Event #{_event_count}: type={event_type}, name={event_name}")
                
                # Internal utility LLM calls (memory selector, etc.) run inside the
                # graph's async context but must never stream tokens to the user.
                if event_type in ("on_chat_model_start", "on_chat_model_stream", "on_chat_model_end"):
                    _ev_run_name = (event.get("metadata") or {}).get("run_name") or event.get("name", "")
                    if _ev_run_name == "memory_selector":
                        continue

                # Reset per-turn token counter when a new model call starts
                if event_type == "on_chat_model_start":
                    _model_turn_tokens = 0
                    _model_turn_start = _time.perf_counter()

                # Handle token streaming from LLM
                elif event_type == "on_chat_model_stream":
                    # Suppress triage/synthesis chunks — they emit structured-output
                    # JSON that would leak into chat. Sub-agent tokens are intentionally
                    # allowed through so the user sees live progress in Thoughts while
                    # N sub-agents run; routing them into per-agent panels is future work.
                    _node = (event.get("metadata") or {}).get("langgraph_node")
                    if _node in ("triage", "synthesis"):
                        continue
                    _token_count += 1
                    chunk_data = event.get("data", {})
                    chunk_obj = chunk_data.get("chunk")
                    if chunk_obj:
                        content = ""
                        reasoning = ""

                        # Check for reasoning content (OpenRouter, DeepSeek-R1 etc.)
                        if hasattr(chunk_obj, 'additional_kwargs'):
                            reasoning = chunk_obj.additional_kwargs.get("reasoning_content", "")

                        # Extract visible content. _ReasoningChatOpenAI clears
                        # chunk_obj.content for reasoning-only chunks upstream, so
                        # this is safe to call unconditionally.
                        is_background = getattr(input_state, "is_background", False)
                        if hasattr(chunk_obj, 'content') and chunk_obj.content:
                            answer = extract_text_from_content(chunk_obj.content)
                            chunk_id = getattr(chunk_obj, 'id', None)
                            if answer and chunk_id:
                                self._stream_text_by_id[chunk_id] = (
                                    self._stream_text_by_id.get(chunk_id, "") + answer
                                )
                            content = extract_text_from_content(chunk_obj.content, include_thinking=is_background)

                        # For background RCA chats, reasoning feeds into incident thoughts
                        if not content and reasoning and is_background:
                            content = reasoning

                        # Background progress may include thinking; the recovery
                        # buffer above deliberately contains only answer text.
                        if content:
                            _model_turn_tokens += 1
                            yield ("token", content)
                            if _token_count <= 5:
                                logger.debug("[WORKFLOW STREAM] Token #%d: %d characters", _token_count, len(content))

                            # Yield usage_update on first chunk and then periodically
                            if _model_turn_tokens == 1 or _model_turn_tokens % _USAGE_UPDATE_INTERVAL == 0:
                                yield ("usage_update", {
                                    "model": input_state.model,
                                    "output_chunks": _model_turn_tokens,
                                    "is_streaming": True,
                                    "session_totals": _session_usage,
                                })

                # Capture state from chain end events
                elif event_type == "on_chain_end" and event_name == "LangGraph":
                    output_data = event.get("data", {}).get("output")
                    if output_data:
                        self._last_state = output_data
                        logger.debug(f"[WORKFLOW STREAM] Captured final state from chain end")
                        # Yield values event for compatibility
                        yield ("values", output_data)

                # Handle model turn completion — extract thinking/text as fallback
                # when on_chat_model_stream didn't fire (LangGraph + Gemini bug)
                elif event_type == "on_chat_model_end":
                    # Don't render orchestrator-aux model turns into the lead's
                    # chat: triage/synthesis use structured output that would
                    # leak as JSON tokens, and sub-agents own their own
                    # tool_capture. For triage/synthesis we still accumulate
                    # usage; sub-agent usage is persisted under child sessions.
                    _meta = event.get("metadata") or {}
                    _node = _meta.get("langgraph_node") or ""
                    _ns = _meta.get("langgraph_checkpoint_ns") or ""
                    _is_subagent = _node == "sub_agent" or "sub_agent:" in _ns
                    _is_orch_aux = _node in ("triage", "synthesis") or any(
                        seg in _ns for seg in ("triage:", "synthesis:")
                    )
                    if _is_orch_aux:
                        _aux_output = (event.get("data") or {}).get("output")
                        _aux_usage = getattr(_aux_output, "usage_metadata", None) if _aux_output else None
                        if _aux_usage:
                            _aux_norm = normalize_usage(_aux_usage)
                            input_tokens = _aux_norm.input_tokens
                            output_tokens = _aux_norm.output_tokens
                            from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker
                            estimated_cost = LLMUsageTracker.calculate_cost(
                                input_tokens, output_tokens, input_state.model or "",
                                cached_input_tokens=_aux_norm.cache_read_tokens,
                                cache_write_tokens=_aux_norm.cache_write_tokens,
                            )
                            _session_usage["total_input_tokens"] += input_tokens
                            _session_usage["total_output_tokens"] += output_tokens
                            _session_usage["total_cost"] += estimated_cost
                            _session_usage["request_count"] += 1
                        continue
                    if _is_subagent:
                        continue
                    chunk_data = event.get("data", {})
                    output = chunk_data.get("output")
                    if output:
                        # Prefer the complete answer, including when a provider
                        # streamed thinking but only returned text at model end.
                        answer = extract_text_from_content(getattr(output, 'content', None))
                        msg_id = getattr(output, 'id', None)
                        if answer and msg_id:
                            self._stream_text_by_id[msg_id] = answer

                        # Process tool calls
                        has_tool_calls = getattr(output, 'tool_calls', None)
                        has_raw_tool_calls = getattr(output, 'additional_kwargs', {}).get('tool_calls')
                        if has_tool_calls or has_raw_tool_calls:
                            self._process_tool_calls_from_chunk(output, tool_capture)
                            logger.debug(f"[WORKFLOW STREAM] Detected tool calls (lc={bool(has_tool_calls)}, raw={bool(has_raw_tool_calls)})")

                        # Fallback: if streaming didn't yield tokens for this turn,
                        # extract thinking + text from the complete response.
                        # This handles ChatGoogleGenerativeAI which doesn't stream
                        # when tools are bound in LangGraph (langgraph#4877).
                        if _model_turn_tokens == 0:
                            content = ""
                            is_background = getattr(input_state, "is_background", False)
                            if hasattr(output, 'content') and output.content:
                                content = extract_text_from_content(output.content, include_thinking=is_background)
                            if not content and hasattr(output, 'additional_kwargs'):
                                reasoning = output.additional_kwargs.get("reasoning_content", "")
                                if reasoning and is_background:
                                    content = reasoning
                            if content:
                                logger.info(f"[STREAM FALLBACK] Extracted {len(content)} chars from on_chat_model_end (streaming didn't fire)")
                                yield ("token", content)

                        # Extract provider-reported usage_metadata for accurate tracking
                        usage_meta = getattr(output, 'usage_metadata', None)
                        if usage_meta:
                            _norm = normalize_usage(usage_meta)
                            input_tokens = _norm.input_tokens
                            output_tokens = _norm.output_tokens
                            total_tokens = usage_meta.get('total_tokens', 0)
                            output_details = usage_meta.get('output_token_details', {})
                            cached_input_tokens = _norm.cache_read_tokens
                            response_time_ms = int((_time.perf_counter() - _model_turn_start) * 1000) if _model_turn_start else 0

                            # Calculate cost from provider-reported counts
                            from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker
                            estimated_cost = LLMUsageTracker.calculate_cost(
                                input_tokens, output_tokens, input_state.model or "",
                                cached_input_tokens=cached_input_tokens,
                                cache_write_tokens=_norm.cache_write_tokens,
                            )

                            # Accumulate session totals
                            _session_usage["total_input_tokens"] += input_tokens
                            _session_usage["total_output_tokens"] += output_tokens
                            _session_usage["total_cost"] += estimated_cost
                            _session_usage["request_count"] += 1

                            if cached_input_tokens > 0:
                                logger.info(
                                    f"[USAGE] {input_state.model}: {input_tokens}+{output_tokens} tokens "
                                    f"({cached_input_tokens} cached), "
                                    f"${estimated_cost:.6f}, session total: ${_session_usage['total_cost']:.6f}"
                                )
                            else:
                                logger.info(
                                    f"[USAGE] {input_state.model}: {input_tokens}+{output_tokens} tokens, "
                                    f"${estimated_cost:.6f}, session total: ${_session_usage['total_cost']:.6f}"
                                )

                            yield ("usage_final", {
                                "model": input_state.model,
                                "input_tokens": input_tokens,
                                "output_tokens": output_tokens,
                                "total_tokens": total_tokens,
                                "output_token_details": output_details,
                                "estimated_cost": estimated_cost,
                                "response_time_ms": response_time_ms,
                                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                "session_totals": _session_usage.copy(),
                            })
                            _model_turn_start = None
                        else:
                            logger.warning(f"[USAGE] No usage_metadata on on_chat_model_end for {input_state.model}")
                
                # Periodic state snapshots (for incremental saves)
                elif event_type == "on_chain_stream":
                    stream_data = event.get("data", {}).get("chunk")
                    if stream_data and isinstance(stream_data, dict):
                        # Update state with intermediate results
                        if self._last_state is None:
                            self._last_state = stream_data
                        elif hasattr(self._last_state, 'get'):
                            self._last_state.update(stream_data)
                
            logger.info(f"[WORKFLOW STREAM] Completed: {_event_count} events, {_token_count} tokens streamed")

        except Exception as stream_exception:
            logger.exception(f"[WORKFLOW STREAM ERROR] Exception in workflow stream for session {input_state.session_id}: {stream_exception}")
            raise

        # Consolidate message chunks and save final state
        self._consolidate_message_chunks()
        
        # Save final state (only if we have more than just the initial user message)
        if self._last_state and input_state.session_id and input_state.user_id:
            session_id = self._get_state_attr(self._last_state, 'session_id')
            user_id = self._get_state_attr(self._last_state, 'user_id')
            messages = self._get_state_attr(self._last_state, 'messages', [])
            
            # Only save if we have more than just the initial user message (which was saved immediately)
            if session_id and user_id and messages and len(messages) > 1:
                messages_full = messages
                messages_for_context = messages_full

                # Check if context compression is needed
                model = self._get_state_attr(self._last_state, 'model')
                if model:
                    compressed_messages, was_compressed = ChatContextManager.compress_context_if_needed(
                        session_id, user_id, messages_full, model
                    )
                    if was_compressed:
                        messages_for_context = compressed_messages
                        logger.info(f"Context compression: {len(compressed_messages)} messages preserved for session {session_id}")

                # Save context history (complete conversation including AI responses and tool calls)
                success = LLMContextManager.save_context_history(session_id, user_id, messages_for_context, tool_capture)
                if success:
                    logger.debug(f"[WORKFLOW FINAL] Successfully saved final context for session {session_id} ({len(messages_for_context)} messages)")
                else:
                    logger.warning(f"[WORKFLOW FINAL] Failed to save final context for session {session_id}")

                # Save durable learnings from this conversation to org memory (non-blocking).
                # The collector is a new task, so a Slack guest pin does not follow it.
                try:
                    from services.memory.collector import extract_memories_from_session
                    from services.memory.personal import asked_in_person, personal_owner
                    from utils.auth.connector_access import role_account
                    access_as = (getattr(self, "_trigger_metadata", None) or {}).get("access_as")
                    # The task would judge the account's role. A run that must not use it saves nothing.
                    if role_account(user_id) == user_id:
                        extract_memories_from_session.delay(
                            session_id=session_id,
                            user_id=user_id,
                            access_as=access_as,
                            # Personal memory is for a person's own chat. Only this
                            # process knows whether that is what this run was.
                            personal=(
                                asked_in_person(input_state)
                                and personal_owner(user_id) is not None
                            ),
                        )
                except Exception:
                    logger.debug("[WORKFLOW FINAL] Memory save enqueue failed")

                # Append only this turn's new messages to the UI column so RCA
                # compression (or any future state rewrite) can't truncate the
                # persisted chat history.
                turn_langchain = messages[history_prefix_len:]
                tool_capture = getattr(self.agent, 'tool_capture_instance', None)
                turn_ui_messages = self._convert_to_ui_messages(turn_langchain, tool_capture)
                ui_success = self._append_new_turn_ui_messages(
                    session_id, user_id, turn_ui_messages, self._ui_state
                )
                logger.debug(f"[WORKFLOW FINAL] UI messages save success: {ui_success}")
            elif session_id and user_id and messages and len(messages) == 1:
                logger.debug(f"[WORKFLOW FINAL] Skipping save - only user message present (already saved immediately)")
            else:
                logger.debug(f"[WORKFLOW FINAL] Skipping save - no messages to save")

    def _consolidate_message_chunks(self):
        """Consolidate AIMessageChunk objects into proper AIMessage objects."""
        if self._last_state is None:
            return
            
        messages = self._get_state_attr(self._last_state, 'messages', [])
        if not messages:
            return
        
        # Restore original tool_call_ids using ORDER-AWARE matching
        # LangGraph mutates tool_call_id during state updates for parallel/repeated tools
        # Match tool_calls from AIMessages to ToolMessages in sequential order
        
        import hashlib
        import json as json_lib
        
        # Build ordered list of tool_call_ids from AIMessages (execution order)
        # Use dict to preserve order while deduplicating
        ordered_tool_ids_dict = {}
        for msg in messages:
            if isinstance(msg, AIMessage) and hasattr(msg, 'tool_calls') and msg.tool_calls:
                for tool_call in msg.tool_calls:
                    if isinstance(tool_call, dict):
                        tool_id = tool_call.get('id')
                        if tool_id and tool_id not in ordered_tool_ids_dict:
                            ordered_tool_ids_dict[tool_id] = True
                            logger.info(f"LIVE RESTORE: Registered tool_call[{len(ordered_tool_ids_dict)-1}]: {tool_id}")
        
        ordered_tool_ids = list(ordered_tool_ids_dict.keys())
        
        # Collect ToolMessages in order with their indices
        tool_message_indices = []
        for i, msg in enumerate(messages):
            msg_type = type(msg).__name__
            if 'Tool' in msg_type:
                tool_message_indices.append(i)
        
        # Match ToolMessages to tool_call_ids by position (1:1 mapping)
        # Assumption: ToolMessages appear in same order as tool_calls in AIMessages
        if len(tool_message_indices) == len(ordered_tool_ids):
            for tm_idx, correct_id in zip(tool_message_indices, ordered_tool_ids):
                msg = messages[tm_idx]
                current_id = getattr(msg, 'tool_call_id', None)
                if current_id != correct_id:
                    logger.info(f"RESTORING tool_call_id for Message {tm_idx}: {current_id} → {correct_id} (positional match)")
                    msg.tool_call_id = correct_id
        else:
            logger.warning(f"LIVE RESTORE: Mismatch in counts - {len(tool_message_indices)} ToolMessages vs {len(ordered_tool_ids)} tool_calls")
        
        # DEBUG: Log ToolMessage IDs at the START of consolidation (after restoration)
        for i, msg in enumerate(messages):
            msg_type = type(msg).__name__
            if 'Tool' in msg_type:
                tool_call_id = getattr(msg, 'tool_call_id', 'NO_ID')
                try:
                    content = json.loads(getattr(msg, 'content', '{}'))
                    command = content.get('final_command', 'NO_COMMAND')[:50]
                except:
                    command = 'PARSE_ERROR'
                logger.info(f"CONSOLIDATION START: Message {i} is ToolMessage with tool_call_id={tool_call_id}, command={command}")
            
        consolidated_messages = []
        chunk_builders = {}
        agent_processed_ids = set()
        
        # Identify messages already processed by the agent
        for msg in messages:
            if isinstance(msg, AIMessage) and hasattr(msg, 'tool_calls') and msg.tool_calls:
                for tool_call in msg.tool_calls:
                    tool_call_id = tool_call.get('id', '')
                    if tool_call_id and 'run-' in tool_call_id and '_' in tool_call_id:
                        agent_processed_ids.add(msg.id)
                        break
        
        # Process chunks
        for msg in messages:
            if isinstance(msg, AIMessageChunk):
                if msg.id in agent_processed_ids:
                    logger.debug(f"CONSOLIDATION: Skipping chunk for agent-processed message ID: {msg.id}")
                    continue
                
                # Initialize or get builder for this chunk
                builder = chunk_builders.get(msg.id)
                if builder is None:
                    builder = {
                        "content": "",
                        "additional_kwargs": msg.additional_kwargs.copy() if msg.additional_kwargs else {},
                        "response_metadata": msg.response_metadata.copy() if msg.response_metadata else {},
                        "tool_calls": msg.tool_calls.copy() if hasattr(msg, 'tool_calls') and msg.tool_calls else [],
                        "id": msg.id,
                        "usage_metadata": None,
                    }
                    chunk_builders[msg.id] = builder

                # Accumulate content (handles Gemini thinking model list format)
                msg_content = extract_text_from_content(msg.content or "", include_thinking=False)
                builder["content"] += msg_content

                # Process tool calls
                self._process_tool_calls_for_chunk(msg, builder)

                # Keep the latest usage_metadata
                if getattr(msg, 'usage_metadata', None):
                    builder["usage_metadata"] = msg.usage_metadata

                # Check if this is a terminating chunk
                finish_reason = None
                if isinstance(msg.response_metadata, dict):
                    finish_reason = msg.response_metadata.get("finish_reason")

                # Finalize AIMessage if terminating
                if finish_reason in ("tool_calls", "stop"):
                    if builder["tool_calls"]:
                        logger.debug(f"CONSOLIDATION: Reconstructed {len(builder['tool_calls'])} tool calls for message {msg.id}")
                    
                    cleaned_tool_calls = self._clean_tool_calls(builder["tool_calls"])

                    # Tool call IDs: OpenAI uses "call_xxx", Gemini uses "tool_xxx", Claude uses "toolu_xxx"
                    # Only skip if ALL tool calls have malformed/empty IDs
                    has_valid_tool_calls = any(
                        str(tc.get('id', '')).startswith('call_') or 
                        str(tc.get('id', '')).startswith('tool_') or
                        str(tc.get('id', '')).startswith('toolu_')
                        for tc in cleaned_tool_calls
                    )
                    
                    # Create AIMessage if it has valid tool calls OR if it has content
                    if has_valid_tool_calls or builder["content"] or not cleaned_tool_calls:
                        ai_msg = self._create_ai_message_from_builder(builder, cleaned_tool_calls)
                        consolidated_messages.append(ai_msg)
                        logger.debug(f"CONSOLIDATION: Created AIMessage {msg.id} with {len(cleaned_tool_calls)} tool calls")
                    else: 
                        logger.warning(f"CONSOLIDATION: Skipping AIMessage {msg.id} - no valid tool calls or content")
                    del chunk_builders[msg.id]
            else:
                # Non-chunk messages can be added directly
                consolidated_messages.append(msg)
        
        # Handle any remaining unfinalized chunks
        for msg_id, builder in chunk_builders.items():
            logger.warning(f"Finalizing unfinished chunk builder for message {msg_id}")
            cleaned_tool_calls = self._clean_tool_calls(builder["tool_calls"])
            has_valid_tool_calls = any(str(tc.get('id', '')).startswith('call_') for tc in cleaned_tool_calls)
            if has_valid_tool_calls or builder["content"] or not cleaned_tool_calls:
                ai_msg = self._create_ai_message_from_builder(builder, cleaned_tool_calls)
                consolidated_messages.append(ai_msg)
            else:
                logger.warning(f"CONSOLIDATION: Skipping unfinished message {msg_id} - no valid tool calls or content")
        
        # Remove duplicates
        final_messages = self._deduplicate_messages(consolidated_messages)

        # Recover answer text missing from the final AIMessage
        # (cancellation before LangGraph commits the complete response).
        if self._stream_text_by_id:
            for msg in final_messages:
                if not isinstance(msg, AIMessage):
                    continue
                current = extract_text_from_content(msg.content)
                if current:
                    continue
                recovered = self._stream_text_by_id.get(getattr(msg, "id", None), "")
                if recovered:
                    if isinstance(msg.content, list):
                        # Keep thought/tool signatures in context for the next
                        # model call. UI conversion drops the thinking blocks.
                        msg.content = [*msg.content, {"type": "text", "text": recovered}]
                    else:
                        msg.content = recovered
        
        # DEBUG: Log all ToolMessage IDs after deduplication
        for i, msg in enumerate(final_messages):
            msg_type = type(msg).__name__
            if 'Tool' in msg_type:
                tool_call_id = getattr(msg, 'tool_call_id', 'NO_ID')
                try:
                    content = json.loads(getattr(msg, 'content', '{}'))
                    command = content.get('final_command', 'NO_COMMAND')[:50]
                except:
                    command = 'PARSE_ERROR'
                logger.info(f"AFTER DEDUP: Message {i} is ToolMessage with tool_call_id={tool_call_id}, command={command}")
        
        # Update the state and record placeholder warnings
        self._set_state_attr(self._last_state, 'messages', final_messages)
        has_placeholders = self._scan_for_placeholders(final_messages)
        self._set_state_attr(self._last_state, 'placeholder_warning', has_placeholders)
        if has_placeholders:
            logger.warning("Placeholder tokens detected in AI response. Prompt will reinforce tool usage next turn.")

        # Persist last tool failure metadata (if any) for prompt reinforcement
        last_failure = self._extract_last_tool_failure(final_messages)
        self._set_state_attr(self._last_state, 'last_tool_failure', last_failure)
        if last_failure:
            logger.warning(
                "Tool failure detected: %s - %s",
                last_failure.get('tool_name'),
                last_failure.get('message', '')[:120]
            )
        logger.info(f"Consolidated {len(messages)} messages into {len(final_messages)} messages")

    def _collect_remaining_tool_messages(self):
        """Collect any remaining ToolMessage instances from the ToolContextCapture
        (if present) and append them to the last state so they are persisted when
        the workflow is cancelled.
        This is a NO-OP when no tool capture instance exists or when there is no
        last_state available. It is safe to call multiple times.
        """
        tool_capture = getattr(self.agent, "tool_capture_instance", None)
        if tool_capture is None or self._last_state is None:
            return

        try:
            remaining_messages = tool_capture.get_collected_tool_messages()
        except Exception as e:
            logger.warning(f"Failed to collect remaining tool messages: {e}")
            remaining_messages = []

        if not remaining_messages:
            return

        logger.info(
            f"WORKFLOW: Appending {len(remaining_messages)} remaining tool messages before consolidation"
        )

        if hasattr(self._last_state, "get"):
            self._last_state["messages"].extend(remaining_messages)
        else:
            self._last_state.messages.extend(remaining_messages)

    def _convert_to_ui_messages(self, llm_messages, tool_capture=None):
        """Convert LLM messages to UI format for frontend display."""
        ui_messages = []
        tool_messages = []
        message_id = 1
        
        # First pass: Create UI messages for all AI messages
        for msg in llm_messages:
            msg_type = type(msg).__name__

            if 'System' in msg_type:
                continue
                
            if 'Human' in msg_type:
                content = str(getattr(msg, 'content', ''))
                # Do not include our special cancellation message in the UI
                if '[URGENT CANCELLATION]' in content:
                    continue

                # Skip scaffold messages (background chat prompts not authored by the user)
                if getattr(msg, 'additional_kwargs', {}).get('is_rca_scaffold'):
                    continue

                # Strip context wrapper — backend wraps user questions in
                # <user_message> tags for the LLM; store only the raw question.
                match = _USER_MESSAGE_RE.search(content)
                if match:
                    content = match.group(1).strip()
                    
                ui_messages.append({
                    'message_number': message_id,
                    'text': content,
                    'sender': 'user',
                    'isCompleted': True
                })
                message_id += 1
                
            elif 'AI' in msg_type:
                raw_content = getattr(msg, 'content', '')
                # Skip synthetic RCA summary injected by _compress_rca_context
                if isinstance(raw_content, str) and raw_content.startswith(RCA_SUMMARY_PREFIX):
                    continue
                # Extract text content (handles Gemini thinking model list format)
                content = extract_text_from_content(raw_content)
                has_tool_calls = (
                    getattr(msg, 'tool_calls', [])
                    or getattr(msg, 'additional_kwargs', {}).get('tool_calls', [])
                )
                if not content and has_tool_calls:
                    content = extract_text_from_content(raw_content, include_thinking=False)
                
                # Get the AIMessage's run_id for consistency (needed regardless of tool calls)
                run_id = getattr(msg, 'id', None)
                
                # Get tool calls (prioritize primary attribute)
                tool_calls = getattr(msg, 'tool_calls', [])
                if not tool_calls and hasattr(msg, 'additional_kwargs'):
                    tool_calls = msg.additional_kwargs.get('tool_calls', [])
                    logger.warning(f"UI CONVERSION: Using fallback tool_calls from additional_kwargs for message ID: {run_id}")

                ui_tool_calls = []
                
                if tool_calls:
                    for tool_call in tool_calls:
                        tool_name = tool_call.get('name') or (tool_call.get('function', {}).get('name'))
                        args_str = tool_call.get('args') or (tool_call.get('function', {}).get('arguments', '{}'))     
                        
                        # Use the consistent tool call ID that matches our agent processing
                        tool_call_id = tool_call.get('id')
                        
                        try:
                            tool_args = json.loads(args_str) if isinstance(args_str, str) else args_str
                        except json.JSONDecodeError:
                            # Judged as the text it is: wrapped, a personal
                            # call cut short would no longer read as one.
                            tool_args = args_str if tool_name in MEMORY_TOOLS else {'raw': args_str}

                        ui_tool_calls.append({
                            'id': tool_call_id,
                            'run_id': run_id,
                            'tool_name': tool_name,
                            'input': json.dumps(saved_input(tool_name, tool_args)),
                            'output': None,
                            'status': 'running',
                            'timestamp': datetime.now().isoformat()
                        })
                
                ui_message = {
                    'message_number': message_id,
                    'run_id': run_id,
                    'text': content,
                    'sender': 'bot',
                    'isCompleted': True,
                }
                if ui_tool_calls:
                    ui_message['toolCalls'] = ui_tool_calls
                ui_messages.append(ui_message)
                message_id += 1
                
            elif 'Tool' in msg_type:
                tool_messages.append(msg)
                continue
        
        # Second pass: Process Tool messages to update existing bot messages
        ui_messages = self._associate_tool_calls_with_output(ui_messages, tool_messages)
        
        # Inject any pending RCA context updates
        ui_messages = self._inject_rca_context_updates(ui_messages)

        return ui_messages

    def _inject_rca_context_updates(self, ui_messages: list) -> list:
        """Place correlated RCA context updates at the end of the investigation."""
        try:
            if not hasattr(self, "_last_state"):
                return ui_messages
            pending_updates = getattr(self, "_rca_ui_updates", None)
            if not pending_updates:
                if isinstance(self._last_state, dict):
                    pending_updates = self._last_state.get("rca_ui_updates")
                else:
                    pending_updates = getattr(self._last_state, "rca_ui_updates", None)
            if not pending_updates:
                return ui_messages

            for update in pending_updates:
                tool_call_id = update.get("tool_call_id")
                injected_at = update.get("injected_at")
                content = update.get("content", "")
                if not tool_call_id:
                    continue

                # Avoid duplicate injection
                already_present = False
                for msg in ui_messages:
                    for tc in msg.get("toolCalls", []) or []:
                        if tc.get("id") == tool_call_id:
                            already_present = True
                            break
                    if already_present:
                        break
                if already_present:
                    continue

                # Output redaction (Hook 3): RCA context payloads come from
                # PagerDuty incident bodies which can carry tokens. Every
                # other writer to tool_call['output'] in this file runs
                # through _redact_for_ui; skipping it here would let raw
                # secrets land in chat_sessions.messages unredacted.
                redacted_content = self._redact_for_ui(
                    content, tool_name="rca_context_update"
                )
                
                context_update_message = {
                    "message_number": len(ui_messages) + 1,
                    "text": "",
                    "sender": "bot",
                    "isCompleted": True,
                    "timestamp": injected_at,
                    "toolCalls": [{
                        "id": tool_call_id,
                        "run_id": None,
                        "tool_name": "rca_context_update",
                        "input": json.dumps({
                            "update_count": update.get("update_count", 1),
                            "source": update.get("source", "pagerduty"),
                            "injected_at": injected_at,
                            # What tells a later save that these are in the chat already.
                            "update_ids": update.get("update_ids") or [],
                        }),
                        "output": redacted_content,
                        "status": "completed",
                        "timestamp": injected_at or datetime.now().isoformat(),
                    }],
                }

                # Insert after the last bot message with tool calls (most recent investigation step)
                insert_index = len(ui_messages)
                for idx in range(len(ui_messages) - 1, -1, -1):
                    msg = ui_messages[idx]
                    if msg.get("sender") == "bot" and msg.get("toolCalls"):
                        insert_index = idx + 1
                        break
                
                ui_messages.insert(insert_index, context_update_message)

            # Renumber all messages after insertion
            for idx, msg in enumerate(ui_messages):
                msg["message_number"] = idx + 1

        except Exception as exc:
            logger.warning("Failed to inject RCA context updates: %s", exc)
        return ui_messages
    
    def _save_ui_messages(self, session_id: str, user_id: str, ui_messages: list, ui_state: Optional[dict] = None) -> bool:
        """Save UI-formatted messages and UI state to the database."""
        try:
            from utils.db.connection_pool import db_pool
            
            with db_pool.get_user_connection() as conn:
                cursor = conn.cursor()
                if not set_rls_context(cursor, conn, user_id, log_prefix="[Workflow:SaveMessages]"):
                    return False
                
                # Update the messages field (UI format) and ui_state in the existing session
                if ui_state is not None:
                    cursor.execute(f"""
                        UPDATE chat_sessions 
                        SET messages = %s, ui_state = {_UI_STATE_KEEPING_DM_THREADS}, updated_at = %s
                        WHERE id = %s
                    """, (json.dumps(ui_messages), json.dumps(ui_state), datetime.now(), session_id))
                else:
                    # Fallback to only updating messages if no UI state provided
                    cursor.execute("""
                        UPDATE chat_sessions 
                        SET messages = %s, updated_at = %s
                        WHERE id = %s
                    """, (json.dumps(ui_messages), datetime.now(), session_id))
                
                if cursor.rowcount > 0:
                    conn.commit()
                    logger.info(f"Updated UI messages{' and state' if ui_state else ''} for session {session_id}")
                    return True
                else:
                    logger.warning(f"No rows updated when saving UI messages for session {session_id} (RLS or missing session)")
                    return False
                    
        except Exception as e:
            logger.exception(f"Error saving UI messages: {e}")
            return False

    def _append_new_turn_ui_messages(
        self,
        session_id: str,
        user_id: str,
        turn_ui_messages: list,
        ui_state: Optional[dict] = None,
    ) -> bool:
        """Append this turn's UI messages to chat_sessions.messages (never overwrite).

        Dedupes the leading user bubble against the last existing message,
        since handle_immediate_save already wrote it on receipt.
        """
        try:
            from utils.db.connection_pool import db_pool

            if not turn_ui_messages and ui_state is None:
                return True

            with db_pool.get_user_connection() as conn:
                cursor = conn.cursor()
                if not set_rls_context(cursor, conn, user_id, log_prefix="[Workflow:AppendMessages]"):
                    return False

                cursor.execute(
                    "SELECT messages FROM chat_sessions WHERE id = %s FOR UPDATE",
                    (session_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    logger.warning(
                        f"Session {session_id} not found for UI append (RLS or missing session)"
                    )
                    return False

                existing = row[0] if row[0] else []
                if not isinstance(existing, list):
                    existing = []

                # Drop mid-stream `_streaming` rows before computing dedup and
                # the merged write-back. Those rows are appended by
                # save_streaming_chat_message during token streaming and
                # removed seconds later by finalize_streaming_chat_message —
                # but in background-task ordering they're still present here
                # and would mask the seeded user row from
                # create_background_chat_session, causing the dedup below to
                # never match the real prior user message. Net effect: the
                # user's question persisted twice and message_number got a
                # gap (1 → 3 → 4) once finalize wiped the streaming row.
                existing = [
                    m for m in existing
                    if not (isinstance(m, dict) and m.get('_streaming'))
                ]

                # An alert this run read may be in the chat already: another run's
                # end saves what was read and not yet saved.
                from chat.background.context_updates import cards_not_in_chat
                to_append = cards_not_in_chat(existing, list(turn_ui_messages))
                existing, late = _results_added_this_turn(existing, to_append)
                if _begins_with_saved_question(existing, to_append):
                    to_append = to_append[1:]

                next_num = len(existing) + 1
                for m in to_append + late:
                    m['message_number'] = next_num
                    next_num += 1

                merged = existing + to_append + late

                if ui_state is not None:
                    cursor.execute(
                        f"""
                        UPDATE chat_sessions
                        SET messages = %s, ui_state = {_UI_STATE_KEEPING_DM_THREADS}, updated_at = %s
                        WHERE id = %s
                        """,
                        (json.dumps(merged), json.dumps(ui_state), datetime.now(), session_id),
                    )
                else:
                    cursor.execute(
                        """
                        UPDATE chat_sessions
                        SET messages = %s, updated_at = %s
                        WHERE id = %s
                        """,
                        (json.dumps(merged), datetime.now(), session_id),
                    )
                conn.commit()
                logger.info(
                    f"Appended {len(to_append)} UI messages (total {len(merged)}) "
                    f"for session {session_id}"
                )
                return True

        except Exception as e:
            # Broad catch: DB/persistence errors must not abort the workflow.
            logger.exception(f"Error appending UI messages: {e}")
            return False

    def _redact_for_ui(self, content: Any, tool_name: str = "") -> str:
        """Output redaction (Hook 3) on tool output as it is stitched onto
        the persisted UI transcript.

        Hook 1 redacts ``send_tool_completion``'s outbound payload; this hook
        covers the parallel assignment to ``tool_call['output']`` that lands
        in ``chat_sessions.messages`` (rendered by the UI on reload) and that
        Hook 1 never sees. Idempotent; fail-open on any unexpected error.
        """
        text = str(content or "")
        if not text or not _guardrails_config.enabled:
            return text
        try:
            t0 = time.perf_counter()
            redacted, findings = _redact(text)
            if not findings:
                return redacted
            latency_ms = (time.perf_counter() - t0) * 1000.0
            session_id = ""
            user_id = ""
            try:
                session_id = self.config["configurable"]["thread_id"]
            except Exception as e:
                logger.debug(
                    "Output redaction (ui_message): thread_id unavailable; defaulting session_id='': %s",
                    e,
                )
            try:
                user_id = self._get_state_attr(self._last_state, "user_id") or ""
            except Exception as e:
                logger.debug(
                    "Output redaction (ui_message): user_id unavailable; defaulting user_id='': %s",
                    e,
                )
            for idx, f in enumerate(findings):
                try:
                    _emit_redaction(
                        user_id=user_id,
                        session_id=session_id,
                        rule_id=f.rule_id,
                        value_hash=f.value_hash,
                        location="ui_message",
                        tool=tool_name,
                        # Per-call scan latency only on the first finding;
                        # remaining events report 0 so dashboards summing
                        # the field do not overcount by a factor of N.
                        latency_ms=latency_ms if idx == 0 else 0.0,
                    )
                except Exception as audit_err:
                    # Audit emit is best-effort: never let a logger/transport
                    # failure escape and trigger the outer fail-open, which
                    # would return the un-redacted text.
                    logger.warning(
                        "output-redaction ui_message audit emit failed for %s: %s",
                        tool_name,
                        audit_err,
                    )
            return redacted
        except Exception as e:
            logger.exception(f"Output redaction (ui_message) failed open: {e}")
            return text

    def _associate_tool_calls_with_output(self, ui_messages, tool_messages):
        """Associate tool calls with output in the UI messages."""

        # Track which ToolMessages weren't matched so we can positionally
        # recover them — IDs can drift across the LangGraph state boundary,
        # especially on cancellation before tool_call_id restoration runs.
        unmatched_tool_messages: list = []

        for msg in tool_messages:
            tool_call_id = getattr(msg, 'tool_call_id', None)
            
            # Try to parse ToolMessage content as JSON, but handle invalid JSON gracefully
            try:
                tool_content = json.loads(getattr(msg, 'content', '{}'))
                # Only an object can name its command: the output may be a list
                # (MCP tool responses like empty PR lists) or a bare number or string.
                if isinstance(tool_content, dict):
                    command_matching = tool_content.get('final_command')  # Optional - only for cloud_exec
                else:
                    command_matching = None
            except (ValueError, TypeError):  # not JSON, or content blocks, not text
                tool_content = {}
                command_matching = None
            
            if not tool_call_id:
                unmatched_tool_messages.append(msg)
                continue

            updated = False

            # Look through ALL UI messages and check if ANY tool call matches the tool_call_id
            # The tool_call_id is "call_xxx", NOT the AIMessage's run_id "run-xxx"
            for ui_msg in ui_messages:
                if ui_msg.get('sender') == 'bot' and ui_msg.get('toolCalls'):
                    ui_msg_tool_calls = ui_msg.get('toolCalls', [])
                    
                    # Find the specific tool call by matching the tool_call_id
                    for tool_call in ui_msg_tool_calls:
                        # CRITICAL: Match tool_call['id'] (call_xxx) with tool_call_id from ToolMessage
                        if tool_call.get('id') == tool_call_id:
                            # Optional: Double-check by matching commands if available (only for cloud_exec)
                            command_from_ui = None
                            if command_matching:  # Only validate command if it exists
                                try:
                                    ui_input = json.loads(tool_call.get('input', '{}'))
                                    command_from_ui = ui_input.get('command')
                                except (json.JSONDecodeError, AttributeError):
                                    pass # Will still update if IDs match
                                
                                # Validate command match if both are present
                                if command_from_ui and command_matching not in command_from_ui and command_from_ui not in command_matching:
                                    continue
                            
                            # Update the tool call with output (ID match is sufficient)
                            tool_call['output'] = saved_output(tool_call.get('tool_name'), tool_call.get('input'), self._redact_for_ui(
                                getattr(msg, 'content', ''),
                                tool_name=tool_call.get('tool_name') or '',
                            ), getattr(msg, 'name', None))
                            tool_call['status'] = 'completed'
                            tool_call['timestamp'] = datetime.now().isoformat()  # Update timestamp to completion time
                            updated = True
                            break # Found and updated, stop searching this ui_msg
                    
                    if updated:
                        break

            if not updated:
                unmatched_tool_messages.append(msg)

        # Positional fallback: associate any unmatched ToolMessages with the
        # remaining 'running' tool calls in order. Covers cancellations where
        # _consolidate_message_chunks' ID restoration was skipped due to
        # count mismatch.
        if unmatched_tool_messages:
            running_tool_calls = [
                tc
                for ui_msg in ui_messages
                if ui_msg.get('sender') == 'bot' and ui_msg.get('toolCalls')
                for tc in ui_msg['toolCalls']
                if tc.get('status') == 'running'
            ]
            if len(unmatched_tool_messages) != len(running_tool_calls):
                logger.warning(
                    f"Positional tool-output fallback: {len(unmatched_tool_messages)} unmatched "
                    f"ToolMessages vs {len(running_tool_calls)} running UI toolCalls — "
                    f"extras will be dropped"
                )
            for msg, tc in zip(unmatched_tool_messages, running_tool_calls):
                # The pairing is a guess, so a memory tool's result may not be
                # this call's: it is saved only when neither can be personal.
                if getattr(msg, 'name', None) in MEMORY_TOOLS:
                    tc['output'] = withheld_output()
                else:
                    tc['output'] = saved_output(tc.get('tool_name'), tc.get('input'), self._redact_for_ui(
                        getattr(msg, 'content', ''),
                        tool_name=tc.get('tool_name') or '',
                    ), getattr(msg, 'name', None))
                tc['status'] = 'completed'
                tc['timestamp'] = datetime.now().isoformat()

        return ui_messages
        
