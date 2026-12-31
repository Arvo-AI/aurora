from langchain_core.messages import ToolMessage, AIMessage, HumanMessage
import logging
import os
from chat.backend.agent.db import PostgreSQLClient
from chat.backend.agent.llm import LLMManager, ModelConfig
from chat.backend.agent.model_mapper import ModelMapper
from chat.backend.agent.providers import create_chat_model, get_registry
from chat.backend.agent.utils.state import State
from chat.backend.agent.utils.tool_context_capture import ToolContextCapture
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from .tools.cloud_tools import set_websocket_context
from chat.backend.agent.utils.prefix_cache import PrefixCacheManager
from chat.backend.agent.utils.cache_control import (
    CACHE_STYLE_BEDROCK,
    build_cached_system_prompt,
    resolve_cache_style,
)
from chat.backend.agent.utils.usage_normalizer import NormalizedUsage, normalize_usage
from chat.backend.agent.prompt.prompt_builder import build_prompt_segments, assemble_system_prompt_parts, register_prompt_cache_breakpoints
from chat.backend.agent.utils.message_content import without_signed_thinking
from chat.backend.agent.utils.llm_usage_tracker import LLMUsageTracker, LLMUsage
from services.memory.injector import MemoryPrefetch
import time
import asyncio
from datetime import datetime, timezone
from typing import Optional

# Providers that must use their native SDKs even when LLM_PROVIDER_MODE=openrouter,
# because features like Gemini thinking only work with their native SDK.
_DIRECT_ONLY_PROVIDERS = frozenset({"vertex", "ollama", "bedrock"})


def _extract_reasoning_from_delta(delta: dict) -> tuple:
    """Extract reasoning text from an OpenRouter streaming delta.

    Returns (reasoning_text, has_reasoning_details) where has_reasoning_details
    indicates the delta carried a reasoning_details array regardless of whether
    any text was extractable.
    """
    reasoning = delta.get("reasoning") or ""
    reasoning_details = delta.get("reasoning_details")
    has_reasoning_details = bool(reasoning_details) and isinstance(reasoning_details, list)

    if has_reasoning_details:
        parts = [
            detail.get("text", "")
            for detail in reasoning_details
            if isinstance(detail, dict) and detail.get("text")
        ]
        if parts:
            reasoning = (reasoning + "".join(parts)) if reasoning else "".join(parts)

    return reasoning, has_reasoning_details


class _ReasoningChatOpenAI(ChatOpenAI):
    """ChatOpenAI subclass that captures OpenRouter reasoning fields.

    OpenRouter returns reasoning content in delta.reasoning and/or
    delta.reasoning_details, but LangChain's _convert_delta_to_message_chunk
    ignores these fields. This subclass captures them into
    additional_kwargs["reasoning_content"] so workflow.py can separate reasoning
    from user-visible output.

    For Google models via OpenRouter, reasoning arrives in reasoning_details
    (array of objects with .text) rather than the plain reasoning string field.
    When reasoning_details is present, the chunk's content should be treated as
    reasoning — not streamed to the user as normal output.
    """

    def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
        result = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        if result is None:
            return None
        choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
        if not choices:
            return result

        delta = choices[0].get("delta") or {}
        reasoning, has_reasoning_details = _extract_reasoning_from_delta(delta)

        if reasoning and hasattr(result.message, "additional_kwargs"):
            result.message.additional_kwargs["reasoning_content"] = reasoning

        if (reasoning or has_reasoning_details) and not delta.get("content"):
            result.message.content = ""

        return result

class Agent:
    def __init__(self, postgres_client: PostgreSQLClient, websocket_sender=None, event_loop=None, ctx_len=10) -> None:
        self.llm_manager = LLMManager()
        self.postgres_client = postgres_client
        self.ctx_len = ctx_len
        self.websocket_sender = websocket_sender
        self.event_loop = event_loop

    def set_tool_capture(self, tool_capture):
        """Set the tool capture instance to be used by this agent."""
        self.tool_capture_instance = tool_capture
        logging.info(f"Set tool capture instance for agent")

    def update_websocket_sender(self, websocket_sender, event_loop=None):
        """Update the websocket_sender reference for this agent."""
        if not websocket_sender or not event_loop:
            logging.warning("WEBSOCKET DEBUG: Websocket sender  or event loop is None - not updating")
            return
        self.websocket_sender = websocket_sender
        self.event_loop = event_loop
        
        logging.debug(f"WEBSOCKET DEBUG: Updated Agent websocket_sender to {self.websocket_sender}")
    def _cleanup_terraform_files(self, user_id: str = None, session_id: str = None):
        """Clean up terraform files to prevent conflicts and reduce context size."""
        # Sub-agent sessions (id format: "{parent}::sa_*") are read-only and never
        # produce terraform files — skip cleanup so we don't trigger path validation
        # errors on the "::" separator.
        if session_id and "::" in session_id:
            return
        try:
            from chat.backend.agent.tools.iac.iac_write_tool import get_terraform_directory
            
            # Get the terraform directory for this user/session
            if user_id and session_id:
                terraform_dir = get_terraform_directory(user_id, session_id)
            elif user_id:
                terraform_dir = get_terraform_directory(user_id)
            else:
                terraform_dir = get_terraform_directory()
            
            if terraform_dir.exists():
                import shutil
                # Clean up terraform state and cache
                terraform_folder = terraform_dir / ".terraform"
                if terraform_folder.exists():
                    shutil.rmtree(terraform_folder)
                    logging.info(f"Cleaned up .terraform folder at {terraform_folder}")
                
                # Clean up terraform plan files
                for plan_file in terraform_dir.glob("*.tfplan"):
                    plan_file.unlink()
                    logging.info(f"Cleaned up plan file: {plan_file}")
                
                # Clean up terraform lock files
                lock_file = terraform_dir / ".terraform.lock.hcl"
                if lock_file.exists():
                    lock_file.unlink()
                    logging.info(f"Cleaned up lock file: {lock_file}")
                    
                logging.info(f"Successfully cleaned up terraform files for user {user_id}, session {session_id}")
            else:
                logging.info(f"No terraform directory found to clean up for user {user_id}, session {session_id}")
                
        except Exception as e:
            logging.warning(f"Error during terraform cleanup: {e}")
            # Don't raise - cleanup failures shouldn't break the main flow


    # ---------------------------------------------------------------------
    # Agentic multi-tool workflow (cloud orchestration)
    # ---------------------------------------------------------------------
    def _prompt_references_zip(self, prompt: str, attachments: list) -> bool:
        """Return True if the prompt references a known zip file by name or generic keywords."""
        if not prompt:
            return False
        prompt_lower = prompt.lower()
        # Check for generic zip references
        if 'zip' in prompt_lower or 'archive' in prompt_lower:
            return True
        # Check for specific filenames
        if attachments:
            for att in attachments:
                fname = att.get('filename', '').lower()
                if fname and fname in prompt_lower:
                    return True
        return False

    def _get_github_username_for_user(self, user_id: str) -> str:
        """Get GitHub username for ``user_id`` — primary App installation's account_login.

        Org-scoped so org members share the connection: an installation
        linked by any org member resolves, with the user's own link
        preferred for the returned account name.
        """
        try:
            from utils.db.connection_pool import db_pool
            from utils.auth.stateless_auth import get_org_id_for_user

            org_id = get_org_id_for_user(user_id)
            with db_pool.get_admin_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """SELECT gi.account_login
                             FROM user_github_installations ugi
                             JOIN github_installations gi
                                  ON gi.installation_id = ugi.installation_id
                            WHERE (ugi.user_id = %s OR ugi.org_id = %s)
                              AND ugi.disconnected_at IS NULL
                              AND gi.suspended_at IS NULL
                            ORDER BY (ugi.user_id = %s) DESC,
                                     ugi.is_primary DESC, ugi.linked_at DESC
                            LIMIT 1""",
                        (user_id, org_id, user_id),
                    )
                    row = cur.fetchone()
            if row:
                return row[0]
        except Exception as e:
            logging.warning(f"Failed to get GitHub username for user {user_id}: {e}")
        return "YOUR_GITHUB_USERNAME"  # Fallback

    # ------------------------------------------------------------------
    # Helper methods extracted for better readability of agentic flow
    # ------------------------------------------------------------------

    def _log_attachments(self, state: "State") -> None:
        """Log any attachments present in the state for easier debugging."""
        attachments = getattr(state, 'attachments', None)
        if attachments:
            logging.info(f"agentic_tool_flow: State has {len(attachments)} attachments")
            for i, attachment in enumerate(attachments):
                filename = attachment.get('filename', 'unknown')
                is_server_path = attachment.get('is_server_path', False)
                logging.info(f"  Attachment {i}: {filename} (server_path: {is_server_path})")
        else:
            logging.info("agentic_tool_flow: State has no attachments")

    def _fetch_session_files(self, state: "State") -> None:
        """Populate `state.session_files` with any terraform_dir files stored in object storage."""
        try:
            user_id = getattr(state, 'user_id', None)
            session_id = getattr(state, 'session_id', None)
            if user_id and session_id:
                from utils.storage.storage import get_storage_manager
                storage_manager = get_storage_manager(user_id)
                prefix = f"{session_id}/terraform_dir/"
                import time as _time
                _start_ms = _time.perf_counter()
                # Decide if we should fetch storage files now to avoid unnecessary latency
                question_text = getattr(state, 'question', '') or ''
                attachments = getattr(state, 'attachments', [])
                should_fetch_storage = bool(attachments) or self._prompt_references_zip(question_text, attachments) or bool(getattr(state, 'deployment', False))
                if should_fetch_storage:
                    files = storage_manager.list_user_files(user_id, prefix=prefix, max_results=50)
                    _elapsed_ms = (_time.perf_counter() - _start_ms) * 1000.0
                    state.session_files = files
                    logging.info(f"Fetched {len(files)} files from storage for user {user_id}, session {session_id} (took {_elapsed_ms:.1f} ms; max_results=50)")
                else:
                    _elapsed_ms = (_time.perf_counter() - _start_ms) * 1000.0
                    logging.info(f"Skipping storage file fetch (no attachments/zip refs/not deploying) for user {user_id}, session {session_id} (decision took {_elapsed_ms:.1f} ms)")
            else:
                logging.info("Skipping storage file fetch: user_id or session_id missing")
        except Exception as e:
            logging.exception(f"Error fetching session files from storage: {e}")

    async def agentic_tool_flow(
        self,
        state: State,
        *,
        system_prompt_override: Optional[str] = None,
        tool_subset: Optional[list[StructuredTool]] = None,
        max_turns: Optional[int] = None,
    ) -> State:
        """Execute cloud tools using the agentic workflow with streaming callbacks."""
        
        # ------------------------------------------------------------------
        # 1. Pre-run enrichment & quick logging
        # ------------------------------------------------------------------
        self._log_attachments(state)
        self._fetch_session_files(state)
        
        try:
            # Direct imports for LangChain 1.2.6+ - no fallbacks
            from langchain.agents import create_agent
            from langchain_core.callbacks import BaseCallbackHandler
            from .tools.cloud_tools import get_cloud_tools, set_user_context, set_tool_capture
            from .middleware import BedrockPromptCacheMiddleware, ContextTrimMiddleware, _ForceToolChoice

            logging.info(f"agentic_tool_flow: State has user_id {state.user_id} and session_id {state.session_id}")
            # Set user context for tools
            if state.user_id:
                # Validate user_id format
                from utils.auth.stateless_auth import is_valid_user_id
                if not is_valid_user_id(state.user_id):
                    logging.error(f"Invalid user_id format: '{state.user_id}' - must be a non-empty string")
                    # Don't fail completely, but log the error
                
                # Get verified providers (cloud + SkillRegistry-validated integrations)
                provider_preference = getattr(state, 'provider_preference', None)
                if provider_preference is None:
                    try:
                        from chat.background.rca_prompt_builder import get_user_providers
                        provider_preference = get_user_providers(state.user_id)
                    except Exception as e:
                        logging.exception(f"Error getting connected providers: {e}")
                        provider_preference = []
                    state.provider_preference = provider_preference
                
                selected_project_id = getattr(state, 'selected_project_id', None)
                
                # Log connected providers for debugging
                if provider_preference:
                    logging.info(f"Using connected providers from database: {provider_preference} (type: {type(provider_preference)})")
                else:
                    logging.warning("No connected providers found in database")
                
                set_user_context(
                    user_id=state.user_id,
                    session_id=state.session_id,
                    provider_preference=provider_preference,
                    selected_project_id=selected_project_id,
                    state=state,
                    mode=getattr(state, 'mode', None),
                )
                logging.info(f"Set user context for tools: {state.user_id}, session: {state.session_id}, provider: {provider_preference}, project: {selected_project_id}")
            else:
                logging.warning("No user_id in state - tools may fail")

            # Use shared tool_capture instance from workflow if available, otherwise create new one
            tool_capture = getattr(self, 'tool_capture_instance', None)
            if not tool_capture and state.session_id and state.user_id:
                tool_capture = ToolContextCapture(
                    state.session_id, state.user_id,
                    incident_id=getattr(state, 'incident_id', None),
                    org_id=getattr(state, 'org_id', None),
                )
                logging.debug(f"Created new tool capture for session {state.session_id}")
            elif tool_capture:
                logging.debug(f"Using shared tool_capture instance from workflow")
            
            # Always set tool capture in thread-local context so tools can access it
            if tool_capture:
                set_tool_capture(tool_capture)
                logging.debug(f"Set tool capture in thread-local context for session {state.session_id}")

            # Set WebSocket context for tools so they can send completion notifications
            if self.websocket_sender and self.event_loop:
                set_websocket_context(self.websocket_sender, self.event_loop)
                logging.debug("Set WebSocket context for tool completion notifications")
            else:
                logging.warning("No WebSocket sender available - tools won't send completion notifications")

        
            # Build system prompt as ChatPromptTemplate
            # Get the provider preference from the state
            provider_preference = state.provider_preference
            logging.info(f"this bot is using {provider_preference}")
            
            # Determine if long-doc zip is referenced in the prompt for a short note segment
            has_zip_ref = self._prompt_references_zip(
                prompt_text if 'prompt_text' in locals() else getattr(state, 'question', '') or '',
                getattr(state, 'attachments', []),
            )

            # Fire async memory prefetch — runs in parallel with prompt building and tool setup.
            _memory_prefetch = None
            if state.user_id and state.session_id:
                try:
                    _last_msg_content = ""
                    if state.messages:
                        _lm = state.messages[-1]
                        _last_msg_content = _lm.content if isinstance(getattr(_lm, 'content', ''), str) else str(getattr(_lm, 'content', ''))
                    if _last_msg_content:
                        # For sessions that speak on a chat platform (@mention
                        # replies and the post-RCA team-routing agent), always
                        # inject the platform policy memory regardless of the
                        # selector. team_routing has no rca_context, so check
                        # the raw trigger source too.
                        _rca_ctx = getattr(state, "rca_context", None) or {}
                        _src = str(_rca_ctx.get("source") or getattr(state, "trigger_source", None) or "").lower()
                        from services.memory import (
                            JIRA_MEMORY_CATEGORY,
                            JIRA_MEMORY_TITLE,
                            JIRA_POLICY_SOURCES,
                            SERVICENOW_MEMORY_CATEGORY,
                            SERVICENOW_MEMORY_TITLE,
                            SERVICENOW_POLICY_SOURCES,
                            policy_entries_for_source,
                        )
                        _force_entries = policy_entries_for_source(_src) or None
                        # Filters mode never reads the Jira policy, so only Auto mode gets it
                        if _src in JIRA_POLICY_SOURCES:
                            from routes.jira.jira_routes import get_jira_rca_mode
                            if get_jira_rca_mode(state.user_id) == "auto":
                                _force_entries = [(JIRA_MEMORY_CATEGORY, JIRA_MEMORY_TITLE)]
                        elif _src in SERVICENOW_POLICY_SOURCES:
                            from routes.servicenow.tasks import get_rca_mode as _get_servicenow_rca_mode
                            if _get_servicenow_rca_mode(state.user_id) == "auto":
                                _force_entries = [(SERVICENOW_MEMORY_CATEGORY, SERVICENOW_MEMORY_TITLE)]
                        _memory_prefetch = MemoryPrefetch(
                            user_id=state.user_id,
                            session_id=state.session_id,
                            user_message=_last_msg_content,
                            force_entries=_force_entries,
                        )
                        _memory_prefetch.start()
                except Exception as _mpe:
                    logging.debug("Failed to start memory prefetch: %s", _mpe)

            # Build prompt segments in background while getting tools on main thread
            # (get_cloud_tools needs thread-local context for tool_capture/user resolution)
            from concurrent.futures import ThreadPoolExecutor as _TPE
            import contextvars
            # The worker starts with an empty context. A Slack guest's pin must come along.
            _prompt_ctx = contextvars.copy_context()
            with _TPE(max_workers=1) as _pool:
                _prompt_future = _pool.submit(
                    _prompt_ctx.run,
                    build_prompt_segments,
                    provider_preference,
                    getattr(state, "mode", None),
                    has_zip_ref,
                    state,
                )
                tools = get_cloud_tools()
                segments = _prompt_future.result()

            # Collect prefetch result and append injected memories to the prompt
            _injected_memory_chars = 0
            if _memory_prefetch:
                try:
                    injected = await _memory_prefetch.get_result_async(timeout=6.0)
                    if injected:
                        memory_index = segments.knowledge_base_memory or ""
                        segments.knowledge_base_memory = (memory_index + "\n\n" + injected) if memory_index else injected
                        _injected_memory_chars = len(injected)
                except Exception:
                    logging.debug("Memory prefetch result unavailable")

            # Cross-session static prefix first, per-session suffix second; the
            # prompt-cache breakpoint goes between them (utils/cache_control.py).
            static_prompt_text, dynamic_prompt_text = assemble_system_prompt_parts(segments)
            # A sub-agent's role brief is its whole prompt and is stable across its turns
            if system_prompt_override is not None:
                static_prompt_text, dynamic_prompt_text = system_prompt_override, ""
            if tool_subset is not None:
                tools = tool_subset
            else:
                from .rca_switches import TRIMS, investigation_switch
                if investigation_switch(TRIMS, state):
                    from .tools.rca_toolset import investigation_tools
                    tools = investigation_tools(tools)

            prompt_text = ''
            if state.messages and hasattr(state.messages[-1], 'content'):
                # Handle both string and multimodal content
                last_content = state.messages[-1].content
                if isinstance(last_content, str):
                    prompt_text = last_content
                elif isinstance(last_content, list):
                    # Extract text parts
                    prompt_text = ' '.join([p['text'] if isinstance(p, dict) and p.get('type') == 'text' else str(p) for p in last_content])
            # Only include zip-related tools if referenced
            if not self._prompt_references_zip(prompt_text, getattr(state, 'attachments', [])):
                tools = [t for t in tools if getattr(t, 'name', None) not in ('analyze_zip_file',)]
            # What every turn of this investigation re-sends, part by part
            if getattr(segments, "is_rca_background", False) and system_prompt_override is None:
                from .prompt.breakdown import log_prompt_breakdown
                log_prompt_breakdown(segments, tools, injected_memory_chars=_injected_memory_chars)

            # Register canonicalized prefix + tools with cache middleware.
            # Skip for sub-agents: their `system_prompt_override` (the role brief)
            # is not built from `segments`, so registering with `segments=segments`
            # would poison the lead's prefix cache with a mismatched prompt.
            try:
                pcm = PrefixCacheManager.get_instance()
                provider = None
                # Determine provider from state/provider_preference
                pref = getattr(state, 'provider_preference', None)
                if isinstance(pref, list) and pref:
                    provider = pref[0]
                elif isinstance(pref, str):
                    provider = pref

                # Only register cache if provider is set AND we're the lead agent
                if provider and system_prompt_override is None:
                    provider = provider.lower()
                    tenant_id = getattr(state, 'user_id', None) or "public"
                    # Register segmented cache breakpoints: tools, system_invariant, provider_constraints, regional_rules, ephemeral
                    register_prompt_cache_breakpoints(
                        pcm=pcm,
                        segments=segments,
                        tools=tools,
                        provider=provider,
                        tenant_id=tenant_id,
                    )
                    try:
                        from chat.backend.agent.utils.telemetry import emit_vendor_cache_event
                        emit_vendor_cache_event(provider, "segments_registered", {"has_ephemeral": bool(segments.ephemeral_rules)})
                    except Exception:
                        pass
            except Exception as e:
                logging.debug(f"Prefix cache registration failed: {e}")
            # Check if state contains multimodal content to determine model
            has_images = False
            try:
                for message in state.messages:
                    if hasattr(message, 'content') and isinstance(message.content, list):
                        for content_part in message.content:
                            if isinstance(content_part, dict) and content_part.get('type') == 'image_url':
                                has_images = True
                                break
                    if has_images:
                        break
            except Exception as e:
                logging.warning(f"Error checking for multimodal content: {e}")
                
            # Determine which model to use based on user selection and content type
            if state.model:
                # Use selected model from frontend
                model_name = state.model
                logging.info(f"Using user-selected model for agentic workflow: {model_name}")
            elif has_images:
                # Fall back to vision model for images if no model selected
                model_name = ModelConfig.VISION_MODEL
                logging.info(f"Using vision model for agentic workflow: {model_name}")
            else:
                # Default main model
                model_name = ModelConfig.MAIN_MODEL
                logging.info(f"Using default main model for agentic workflow: {model_name}")
            
            
            # Create a custom callback for tracking LLM usage
            class AgentLLMUsageCallback(BaseCallbackHandler):
                """Tracks LLM usage using provider-reported usage_metadata."""
                def __init__(self, user_id: str, session_id: str, model_name: str, api_provider: str,
                             routing_phase: Optional[str] = None):
                    self.user_id = user_id
                    self.session_id = session_id
                    self.model_name = model_name
                    self.api_provider = api_provider
                    self.routing_phase = routing_phase
                    self.current_calls = {}
                    
                def on_llm_start(self, serialized, prompts, run_id=None, **kwargs):
                    """Record call start time."""
                    try:
                        if run_id:
                            self.current_calls[run_id] = {
                                'start_time': time.time()
                            }
                    except Exception as e:
                        logging.warning(f"Error tracking agent LLM start: {e}")
                
                def on_llm_end(self, response, run_id=None, **kwargs):
                    """Track LLM call end using provider-reported usage_metadata."""
                    try:
                        if not run_id or run_id not in self.current_calls:
                            return
                        
                        call_info = self.current_calls.pop(run_id)
                        
                        # Extract real token counts from provider usage_metadata
                        norm = NormalizedUsage()
                        if hasattr(response, 'generations'):
                            for gen_list in response.generations:
                                for gen in gen_list:
                                    msg = getattr(gen, 'message', None)
                                    if msg and getattr(msg, 'usage_metadata', None):
                                        norm = normalize_usage(msg.usage_metadata)
                                        break
                                if norm.input_tokens > 0:
                                    break

                        # Also check llm_output for OpenAI-style token_usage
                        if norm.input_tokens == 0 and hasattr(response, 'llm_output') and response.llm_output:
                            norm = normalize_usage(response.llm_output.get('token_usage', {}))

                        input_tokens = norm.input_tokens
                        output_tokens = norm.output_tokens

                        if input_tokens == 0 and output_tokens == 0:
                            logging.warning(f"No provider usage_metadata for {self.model_name} - tokens will be 0")

                        estimated_cost = LLMUsageTracker.calculate_cost(
                            input_tokens, output_tokens, self.model_name,
                            cached_input_tokens=norm.cache_read_tokens,
                            cache_write_tokens=norm.cache_write_tokens,
                        )
                        
                        usage = LLMUsage(
                            user_id=self.user_id,
                            session_id=self.session_id,
                            model_name=self.model_name,
                            api_provider=self.api_provider,
                            request_type="agent_workflow",
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            estimated_cost=estimated_cost,
                            response_time_ms=int((time.time() - call_info['start_time']) * 1000),
                            error_message=None,
                            request_metadata=(
                                {'agent_executor': True, 'routing_phase': self.routing_phase}
                                if self.routing_phase else {'agent_executor': True}
                            ),
                            cache_read_tokens=norm.cache_read_tokens,
                            cache_write_tokens=norm.cache_write_tokens,
                        )
                        
                        if LLMUsageTracker.store_usage(usage):
                            logging.info(f"Agent LLM Tracked: {self.model_name} - {input_tokens}+{output_tokens} tokens - ${estimated_cost:.6f}")
                        else:
                            logging.warning("Failed to store agent LLM usage")
                    except Exception as e:
                        logging.warning(f"Error tracking agent LLM end: {e}")
            
            # Get provider mode from LLM manager
            provider_mode = self.llm_manager.provider_mode

            # Model routing (background RCA only): a cheap model gathers evidence,
            # the strong model concludes. None when routing does not apply.
            routing_plan = None
            routing_settings = None
            if system_prompt_override is None:
                try:
                    from chat.backend.agent.routing.planner import plan_for_state
                    routing_plan, routing_settings = plan_for_state(
                        state, configured_model=model_name, provider_mode=provider_mode
                    )
                except Exception as e:
                    logging.warning(f"[ModelRouting] planning failed, running unrouted: {e}")
            routing_trace = None
            routing_usage_after = 0
            if routing_plan is not None:
                model_name = routing_plan.strong_model
                from chat.backend.agent.routing import store as routing_store
                from chat.backend.agent.routing.middleware import RoutingTrace
                routing_trace = RoutingTrace(plan=routing_plan)
                routing_usage_after = routing_store.usage_watermark(state.user_id, state.session_id)

            async def _record_routing(completed: bool):
                """Write the routed run to the org's record. Never raises."""
                if routing_trace is None:
                    return
                try:
                    from chat.backend.agent.routing.recorder import finalize
                    trace = routing_middleware.trace if routing_middleware is not None else routing_trace
                    await asyncio.to_thread(
                        finalize, state, trace,
                        usage_after_id=routing_usage_after,
                        provider_mode=provider_mode,
                        completed=completed,
                    )
                except Exception as e:
                    logging.warning(f"[ModelRouting] recording failed: {e}")

            def _build_streaming_llm(name: str, routing_phase: Optional[str] = None, **model_options):
                """Streaming chat model for ``name`` with its own usage callback."""
                # Detect the actual provider from model prefix (e.g., "google/gemini-3.1-pro" → "google")
                detected = ModelMapper.detect_provider(name)
                direct_only = detected in _DIRECT_ONLY_PROVIDERS
                callback = AgentLLMUsageCallback(
                    user_id=state.user_id,
                    session_id=state.session_id,
                    model_name=name,
                    api_provider=detected,
                    routing_phase=routing_phase,
                )
                # Route to native SDK when provider_mode is direct, or when the model's
                # provider requires its native SDK (e.g., Gemini thinking needs ChatGoogleGenerativeAI).
                use_direct = provider_mode != "openrouter" or direct_only
                logging.info(f"Provider routing: model={name}, detected={detected}, mode={provider_mode}, use_direct={use_direct}")
                mode_for_model = "direct" if direct_only else provider_mode
                if use_direct:
                    # A call with its own output limit (the review step) keeps the model's
                    # default effort: deep thinking would use up that limit.
                    if (
                        "max_tokens" not in model_options
                        and get_registry().resolve_provider_name(name, mode_for_model) == "bedrock"
                    ):
                        model_options["use_model_effort"] = True
                    llm = create_chat_model(
                        model=name,
                        temperature=self.llm_manager.main_llm.temperature,
                        provider_mode=mode_for_model,
                        streaming=True,
                        callbacks=[callback],
                        **model_options,
                    )
                    return llm, mode_for_model, use_direct

                # Use OpenRouter mode
                openrouter_api_key = os.getenv("OPENROUTER_API_KEY")
                if not openrouter_api_key:
                    raise ValueError("OPENROUTER_API_KEY environment variable is not set")

                openrouter_model_name = ModelMapper.get_native_name(name, "openrouter")

                # Enable reasoning via OpenRouter's unified reasoning param
                openrouter_model_kwargs = {}
                is_background = getattr(state, "is_background", False)
                if detected == "openai":
                    from chat.backend.agent.providers.openai_provider import OpenAIProvider
                    native = name.split("/", 1)[-1] if "/" in name else name
                    if OpenAIProvider._supports_reasoning(native):
                        openrouter_model_kwargs["extra_body"] = {"reasoning": {"effort": "high"}}
                        logging.info(f"Enabled reasoning effort=high for {openrouter_model_name} via OpenRouter")
                elif detected == "google":
                    # OpenRouter path only. Direct Google SDK uses structured
                    # thinking blocks filtered by include_thinking=False downstream.
                    reasoning_cfg = {"effort": "high"}
                    if not is_background:
                        reasoning_cfg["exclude"] = True
                    openrouter_model_kwargs["extra_body"] = {"reasoning": reasoning_cfg}
                    logging.info(f"Enabled reasoning effort=high for {openrouter_model_name} via OpenRouter (exclude={not is_background})")

                llm = _ReasoningChatOpenAI(
                    model=openrouter_model_name,
                    temperature=self.llm_manager.main_llm.temperature,
                    streaming=True,
                    stream_usage=True,
                    openai_api_base="https://openrouter.ai/api/v1",
                    openai_api_key=openrouter_api_key,
                    callbacks=[callback],
                    request_timeout=120.0,
                    max_retries=3,
                    model_kwargs=openrouter_model_kwargs,
                    **model_options,
                )
                return llm, mode_for_model, use_direct

            streaming_llm, effective_mode, _use_direct = _build_streaming_llm(
                model_name, "conclude" if routing_plan is not None else None
            )

            # Create the agent using new LangChain 1.2.6+ API
            # Tool outputs are capped/summarized upstream (utils/tool_output_cap.py).
            # ContextSafetyMiddleware is a lightweight safety net that also injects
            # correlated RCA context updates into background sessions.
            middlewares = [ContextTrimMiddleware(model_name=model_name)]
            # Label the forced tool_choice by the provider that actually *serves* the
            # model, not its id prefix: under LLM_PROVIDER_MODE=<provider> a clean
            # anthropic/ model is served by e.g. Bedrock, whose client needs a different
            # tool_choice format than the Anthropic API.
            tool_choice_provider = (
                get_registry().resolve_provider_name(model_name, effective_mode)
                if _use_direct
                else "openrouter"
            )
            if getattr(state, "trigger_action_id", None):
                middlewares.insert(
                    0, _ForceToolChoice("trigger_action", provider=tool_choice_provider)
                )
            elif getattr(state, "trigger_rca_requested", False):
                middlewares.insert(
                    0, _ForceToolChoice("trigger_rca", provider=tool_choice_provider)
                )

            # Mark the stable system prompt with a cache breakpoint in the dialect of
            # the provider actually serving the model (cache_control vs Bedrock
            # cachePoint). No-op for providers without a style and tiny prompts.
            serving_provider = get_registry().get_provider(tool_choice_provider)
            system_prompt_for_agent = build_cached_system_prompt(
                model_name,
                static_prompt_text,
                dynamic_prompt_text,
                provider=serving_provider,
            )
            # Routed run: the cheap model gets its own client, usage callback and
            # system prompt (cache markers are per model), and the routing
            # middleware picks between the two on every step.
            routing_middleware = None
            cheap_cache_bedrock = False
            if routing_plan is not None and routing_plan.routed:
                try:
                    from chat.backend.agent.routing.middleware import (
                        GATHER_ADDENDUM, REVIEW_MAX_TOKENS, ModelRoutingMiddleware,
                    )
                    cheap_name = routing_plan.cheap_model
                    cheap_llm, cheap_mode, cheap_direct = _build_streaming_llm(cheap_name, "gather")
                    cheap_provider = get_registry().get_provider(
                        get_registry().resolve_provider_name(cheap_name, cheap_mode)
                        if cheap_direct else "openrouter"
                    )
                    cheap_system_prompt = build_cached_system_prompt(
                        cheap_name,
                        static_prompt_text,
                        # When the cheap model concludes alone it writes the full report.
                        dynamic_prompt_text + (GATHER_ADDENDUM if routing_plan.mode.value == "gather_then_conclude" else ""),
                        provider=cheap_provider,
                    )
                    cheap_cache_bedrock = resolve_cache_style(cheap_provider, cheap_name) == CACHE_STYLE_BEDROCK
                    review_llm = _build_streaming_llm(model_name, "review", max_tokens=REVIEW_MAX_TOKENS)[0]
                    routing_middleware = ModelRoutingMiddleware(
                        routing_plan,
                        routing_settings,
                        models={
                            "gather": cheap_llm,
                            "review": review_llm,
                            "conclude": streaming_llm,
                        },
                        system_prompts={"gather": cheap_system_prompt, "conclude": system_prompt_for_agent},
                    )
                    # Each model is trimmed to its own context window.
                    middlewares[-1] = ContextTrimMiddleware(
                        model_name=model_name, per_model=[(cheap_llm, cheap_name)]
                    )
                    # Outside the context and cache middlewares: they must see the
                    # message list the router hands them.
                    middlewares.insert(len(middlewares) - 1, routing_middleware)
                    logging.info(
                        f"[ModelRouting] session={state.session_id} mode={routing_plan.mode.value} "
                        f"cheap={cheap_name} strong={model_name} reason={routing_plan.reason}"
                    )
                except Exception as e:
                    logging.warning(f"[ModelRouting] setup failed, running on {model_name} only: {e}")
                    routing_middleware = None
                    # No cheap call will happen: record the run as the strong
                    # model's, not as one the cheap model took part in.
                    from dataclasses import replace as _replace
                    from chat.backend.agent.routing.plan import PlanMode
                    routing_trace.plan = _replace(
                        routing_plan,
                        mode=PlanMode.STRONG_ONLY,
                        cheap_model=None,
                        audit=False,
                        reason=f"{routing_plan.cheap_model} could not be set up, {model_name} ran it all",
                    )

            # Native Bedrock also needs explicit points after the tools and the last
            # message; appended last so it marks the final request. In a routed run
            # only the models that take Bedrock cache points get them.
            strong_cache_bedrock = resolve_cache_style(serving_provider, model_name) == CACHE_STYLE_BEDROCK
            if strong_cache_bedrock or (routing_middleware is not None and cheap_cache_bedrock):
                cache_models = None
                if routing_middleware is not None:
                    cache_models = [
                        # The review prompt is cached too: a second review
                        # after a follow-up reads the first one back.
                        *([streaming_llm, review_llm] if strong_cache_bedrock else []),
                        *([cheap_llm] if cheap_cache_bedrock else []),
                    ]
                middlewares.append(BedrockPromptCacheMiddleware(only_for=cache_models))

            agent_graph = create_agent(
                model=streaming_llm,
                tools=tools,
                system_prompt=system_prompt_for_agent,
                middleware=middlewares,
            )

      
            try:         
                # Get recursion limit from environment variable (required)
                env_limit = int(os.environ["AGENT_RECURSION_LIMIT"])
                max_iterations = env_limit
                if max_turns is not None:
                    if max_turns <= 0:
                        raise ValueError("max_turns must be a positive integer")
                    # max_turns is logical ReAct turns (LLM call + tool node = 1 turn).
                    # LangGraph counts each super-step toward recursion_limit, so we
                    # need ~2x + a small buffer for the terminal write_findings call.
                    requested = max_turns * 2 + 2
                    max_iterations = min(requested, env_limit)
                    if requested > env_limit:
                        logging.info(
                            "agent: max_turns=%d wants recursion_limit=%d but "
                            "AGENT_RECURSION_LIMIT=%d caps it — sub-agent will be throttled",
                            max_turns, requested, env_limit,
                        )

                # Prepare chat history for the agent - handle LangChain message objects
                chat_history = []
                
                # Use only the last self.ctx_len messages from history (exclude the current user message)
                prev_messages = state.messages[:-1]
                if len(prev_messages) > self.ctx_len:
                    prev_messages = prev_messages[-self.ctx_len:]

                # Build chat_history by preserving original LangChain message objects
                # so that AIMessage(tool_calls) → ToolMessage pairs stay intact
                # (required by the Anthropic API).
                for msg in prev_messages:
                    if isinstance(msg, HumanMessage):
                        chat_history.append(msg)
                    elif isinstance(msg, AIMessage):
                        msg = msg.model_copy(update={"content": without_signed_thinking(msg.content)})
                        if hasattr(msg, 'tool_calls') and msg.tool_calls:
                            # Preserve the full AIMessage so tool_call ids are kept
                            chat_history.append(msg)
                        else:
                            if msg.content:
                                chat_history.append(msg)
                    elif isinstance(msg, ToolMessage):
                        tool_name = getattr(msg, 'name', 'unknown_tool')
                        tool_result = msg.content

                        if (tool_capture and 
                            hasattr(tool_capture, 'summarized_tool_results') and 
                            hasattr(msg, 'tool_call_id') and 
                            msg.tool_call_id in tool_capture.summarized_tool_results):
                            summarized_data = tool_capture.summarized_tool_results[msg.tool_call_id]
                            tool_result = summarized_data['summarized_output']
                            logging.info(f"Using summarized tool result for {tool_name} in chat history")
                        else:
                            if isinstance(tool_result, str) and len(tool_result) > 4000:
                                tool_result = tool_result[:4000] + "\n...[shortened here to save room. You had all of it when you answered: what you said from it stands]"

                        # Preserve as ToolMessage so the AIMessage→ToolMessage pair stays valid
                        chat_history.append(ToolMessage(
                            content=tool_result,
                            tool_call_id=getattr(msg, 'tool_call_id', ''),
                            name=tool_name,
                        ))
                    elif isinstance(msg, dict):
                        if msg.get("role") == "user":
                            chat_history.append(HumanMessage(content=msg.get("content", "")))
                        elif msg.get("role") == "assistant":
                            tool_calls = msg.get("tool_calls")
                            if tool_calls:
                                chat_history.append(AIMessage(
                                    content=msg.get("content", ""),
                                    tool_calls=tool_calls,
                                ))
                            else:
                                chat_history.append(AIMessage(content=msg.get("content", "")))
                        elif msg.get("role") == "tool":
                            tool_name = msg.get("name", "unknown_tool")
                            tool_result = msg.get("content", "")
                            tool_call_id = msg.get("tool_call_id", "")
                            if tool_call_id:
                                chat_history.append(ToolMessage(
                                    content=tool_result,
                                    tool_call_id=tool_call_id,
                                    name=tool_name,
                                ))
                            else:
                                chat_history.append(HumanMessage(content=f"[Tool Result: {tool_name}] {tool_result}"))
                    else:
                        chat_history.append(HumanMessage(content=getattr(msg, 'content', "")))

                # Drop orphaned ToolMessages at the start whose AIMessage was
                # truncated away — Anthropic rejects tool_result without a
                # preceding tool_use.
                available_tool_call_ids: set = set()
                for m in chat_history:
                    if isinstance(m, AIMessage) and getattr(m, 'tool_calls', None):
                        for tc in m.tool_calls:
                            tc_id = tc.get('id') if isinstance(tc, dict) else getattr(tc, 'id', None)
                            if tc_id:
                                available_tool_call_ids.add(tc_id)

                answered_tool_call_ids: set = set()
                for m in chat_history:
                    if isinstance(m, ToolMessage):
                        tc_id = getattr(m, 'tool_call_id', None)
                        if tc_id:
                            answered_tool_call_ids.add(tc_id)

                cleaned_history = []
                for m in chat_history:
                    if isinstance(m, ToolMessage):
                        tc_id = getattr(m, 'tool_call_id', None)
                        if tc_id and tc_id not in available_tool_call_ids:
                            logging.info(f"Dropping orphaned ToolMessage (tool_call_id={tc_id})")
                            continue
                    if isinstance(m, AIMessage) and getattr(m, 'tool_calls', None):
                        tc_ids = []
                        for tc in m.tool_calls:
                            tc_id = tc.get('id') if isinstance(tc, dict) else getattr(tc, 'id', None)
                            if tc_id:
                                tc_ids.append(tc_id)
                        answered = [tid for tid in tc_ids if tid in answered_tool_call_ids]
                        unanswered = [tid for tid in tc_ids if tid not in answered_tool_call_ids]

                        if tc_ids and not answered:
                            text = m.content or ""
                            if text:
                                cleaned_history.append(AIMessage(content=text))
                            logging.info(f"Stripped orphaned tool_calls from AIMessage ({len(tc_ids)} calls)")
                            continue
                        elif unanswered:
                            kept_calls = [
                                tc for tc in m.tool_calls
                                if (tc.get('id') if isinstance(tc, dict) else getattr(tc, 'id', None)) in answered_tool_call_ids
                            ]
                            patched = AIMessage(content=m.content or "", tool_calls=kept_calls)
                            cleaned_history.append(patched)
                            for uid in unanswered:
                                available_tool_call_ids.discard(uid)
                            logging.info(
                                f"Removed {len(unanswered)} unanswered tool_calls from AIMessage "
                                f"(kept {len(kept_calls)})"
                            )
                            continue
                    cleaned_history.append(m)
                chat_history = cleaned_history


                # Preflight context compression for LLM prompt only (does not alter stored messages)
                if prev_messages:
                    try:
                        from chat.backend.agent.utils.chat_context_manager import ChatContextManager
                        from langchain_core.messages import SystemMessage as _SystemMessage
                        if ChatContextManager.should_summarize_context(prev_messages, model_name):
                            summary_text = ChatContextManager.create_conversation_summary(prev_messages)
                            chat_history = [
                                _SystemMessage(content=(
                                    "[CONVERSATION SUMMARY - Preflight]\n\n"
                                    f"{summary_text}\n\n"
                                    "[END SUMMARY]"
                                ))
                            ]
                            logging.info(f"Preflight context compression applied for session {state.session_id}")
                    except Exception as e:
                        logging.warning(f"Preflight context compression failed: {e}")

                # Execute the agent - get current query from last message
                # For multimodal messages, we need to preserve the entire structure
                if isinstance(state.messages[-1], HumanMessage):
                    current_query = state.messages[-1].content
                    # If content is a list (multimodal), extract just the text for the query
                    # but keep the full message structure in chat_history
                    if isinstance(current_query, list):
                        # Extract text parts for the query string
                        text_parts = []
                        for part in current_query:
                            if isinstance(part, dict) and part.get('type') == 'text':
                                text_parts.append(part.get('text', ''))
                            elif isinstance(part, str):
                                text_parts.append(part)
                        current_query = ' '.join(text_parts)
                        logging.info("Extracted text from multimodal message: %d characters", len(current_query))
                elif isinstance(state.messages[-1], dict):
                    current_query = state.messages[-1].get("content", "")
                else:
                    current_query = str(state.messages[-1])
                    
                # Inject conversation context to help agent remember original goals
                context_injection = ""
                # Not by text: what opened a two-hour conversation is not what it is still about.
                if len(chat_history) > 0 and getattr(state, "trigger_source", None) != "text":
                    # Find the original request (first human message)
                    original_request = None
                    for msg in chat_history:
                        if isinstance(msg, HumanMessage):
                            content = msg.content
                            if isinstance(content, list):
                                text_parts = [p.get('text', '') if isinstance(p, dict) else str(p) for p in content]
                                content = ' '.join(text_parts)
                            if isinstance(content, str) and content.startswith(
                                ("[Tool Result:", "[CONVERSATION SUMMARY")
                            ):
                                continue
                            original_request = content
                            break
                    
                    if original_request and original_request != current_query:
                        context_injection = f"\n\nCONTEXT REMINDER: The original request in this conversation was: '{original_request}'. "
                        context_injection += "If the current message relates to handling errors or changing approaches for that original task, "
                        context_injection += "make sure to apply the same original goal/requirements in the new context."
                        current_query += context_injection
                
                # Build messages list for new create_agent API
                # chat_history already contains proper LangChain message objects
                # with AIMessage→ToolMessage pairs preserved for Anthropic compatibility.
                from langchain_core.messages import SystemMessage
                agent_messages = []
                
                for msg in chat_history:
                    # Convert any stray SystemMessage to HumanMessage to avoid
                    # non-consecutive system messages (Anthropic rejects those).
                    if isinstance(msg, SystemMessage):
                        agent_messages.append(HumanMessage(content=f"[System Context] {msg.content}"))
                    else:
                        agent_messages.append(msg)
                
                # Add current query as HumanMessage
                last_message = state.messages[-1]
                if isinstance(last_message, HumanMessage) and isinstance(last_message.content, list):
                    # Multimodal message - use directly
                    agent_messages.append(HumanMessage(content=last_message.content))
                else:
                    agent_messages.append(HumanMessage(content=current_query))
                
                # Execute the agent workflow using new API with streaming
                try:
                    # Retry logic for network errors
                    for attempt in range(3):
                        try:
                            if attempt and routing_middleware is not None:
                                # The retry starts from the original input again.
                                routing_middleware.restart()
                            # --- Await the guardrails task that was fired concurrently ---
                            from chat.backend.agent.workflow import _guardrail_task_var
                            _pending_rail = _guardrail_task_var.get()
                            if _pending_rail is not None:
                                from guardrails.input_rail import InputRailResult, _FAIL_CLOSED_REASON
                                try:
                                    rail_result: InputRailResult = await _pending_rail
                                except asyncio.CancelledError:
                                    raise
                                except Exception as rail_exc:
                                    logging.warning(
                                        "Input rail task failed for session %s: %s",
                                        state.session_id,
                                        rail_exc,
                                    )
                                    rail_result = InputRailResult(
                                        blocked=True,
                                        reason=_FAIL_CLOSED_REASON,
                                    )
                                finally:
                                    # Clear the context var so it doesn't leak to the next turn
                                    _guardrail_task_var.set(None)

                                if rail_result.blocked:
                                    from utils.security.audit_events import emit_block_event
                                    emit_block_event(
                                        user_id=state.user_id or "",
                                        session_id=state.session_id or "",
                                        layer="input_rail",
                                        tool="agentic_tool_flow",
                                        subject=getattr(state, "question", ""),
                                        reason=rail_result.reason,
                                        latency_ms=rail_result.latency_ms,
                                    )
                                    state.guardrail_blocked = True
                                    return state

                            # Use astream_events for token-by-token streaming
                            logging.info(f"Starting agent token streaming for session {state.session_id}")
                            result = None
                            event_count = 0
                            token_count = 0
                            event_types_seen = set()
                            
                            async for event in agent_graph.astream_events(
                                {"messages": agent_messages},
                                config={"recursion_limit": max_iterations},
                                version="v2"
                            ):
                                event_count += 1
                                event_type = event.get("event")
                                event_name = event.get("name", "")
                                event_types_seen.add(event_type)
                                
                                # Debug: log first 10 events to see what we're getting
                                if event_count <= 10:
                                    logging.info(f"Event #{event_count}: type={event_type}, name={event_name}")
                                
                                # Track tokens (streaming is handled by workflow.py -> main_chatbot.py)
                                if event_type == "on_chat_model_stream":
                                    chunk_data = event.get("data", {})
                                    chunk_obj = chunk_data.get("chunk")
                                    if chunk_obj and hasattr(chunk_obj, 'content') and chunk_obj.content:
                                        token_count += 1
                                        # Log first few tokens for debugging
                                        if token_count <= 5:
                                            logging.info("Streaming token #%d: %d characters", token_count, len(chunk_obj.content))

                                # Handle tool call events
                                elif event_type == "on_chat_model_end":
                                    # Check for tool calls in the final message
                                    chunk_data = event.get("data", {})
                                    output = chunk_data.get("output")
                                    if output and hasattr(output, 'tool_calls') and output.tool_calls:
                                        logging.debug(f"Detected {len(output.tool_calls)} tool calls at model end")
                                        # Mirror tool calls into the locally-bound tool_capture so
                                        # sub-agents (whose tool_capture isn't reachable from the
                                        # parent workflow's _process_tool_calls_from_chunk) still
                                        # build a per-sub-agent tool_history. Lead-agent flows
                                        # already populate via workflow.py — duplicates are
                                        # deduped by tool_call_id in _extract_tool_call_history.
                                        if tool_capture is not None:
                                            for tc in output.tool_calls:
                                                try:
                                                    tc_id = tc.get('id') if isinstance(tc, dict) else getattr(tc, 'id', None)
                                                    tc_name = tc.get('name') if isinstance(tc, dict) else getattr(tc, 'name', None)
                                                    tc_args = tc.get('args') if isinstance(tc, dict) else getattr(tc, 'args', {})
                                                    if not tc_id or not tc_name or tc_args is None:
                                                        continue
                                                    # Register into current_tool_calls so the
                                                    # cloud_tools wrapper can match this call
                                                    # on completion and fire capture_tool_end.
                                                    # Without this, sub-agent execution_steps
                                                    # rows stay status='running' forever.
                                                    try:
                                                        tool_capture.capture_tool_start(tc_name, tc_args, tool_call_id=tc_id)
                                                    except Exception:
                                                        logging.debug("agent: capture_tool_start mirror failed", exc_info=True)
                                                    if not hasattr(tool_capture, 'tool_history'):
                                                        continue
                                                    tool_capture.tool_history.append({
                                                        "tool_call_id": tc_id,
                                                        "tool_name": tc_name,
                                                        "input": tc_args,
                                                        "output_excerpt": "",
                                                        "is_error": False,
                                                        "started_at": datetime.now(timezone.utc).isoformat(),
                                                        "completed_at": None,
                                                    })
                                                except Exception:
                                                    logging.debug("agent: tool_history mirror failed", exc_info=True)
                                elif event_type == "on_tool_end":
                                    # Update the matching tool_history entry with output excerpt.
                                    if tool_capture is not None and hasattr(tool_capture, 'tool_history'):
                                        try:
                                            data = event.get("data", {}) or {}
                                            output = data.get("output")
                                            # The ToolMessage returned by the tool carries the
                                            # tool_call_id that matches the AIMessage tool call
                                            # (and therefore the entry stored at on_chat_model_end).
                                            # event.run_id is the per-node LangGraph UUID, not the
                                            # model-generated tool_call_id, so it never matches.
                                            tc_id = (
                                                getattr(output, 'tool_call_id', None)
                                                or (output.get('tool_call_id') if isinstance(output, dict) else None)
                                                or (data.get("input", {}) or {}).get("tool_call_id")
                                                or event.get("run_id")
                                            )
                                            output_str = ""
                                            is_error = False
                                            if output is not None:
                                                content = getattr(output, 'content', output)
                                                output_str = content if isinstance(content, str) else str(content)
                                                is_error = bool(getattr(output, 'is_error', False) or getattr(output, 'status', '') == 'error')
                                            # Find matching entry by tool_call_id (last write wins)
                                            for entry in reversed(tool_capture.tool_history):
                                                entry_id = entry.get("tool_call_id")
                                                if entry_id and tc_id and entry_id == tc_id and not entry.get("completed_at"):
                                                    entry["output_excerpt"] = output_str[:1000]
                                                    entry["is_error"] = is_error
                                                    entry["completed_at"] = datetime.now(timezone.utc).isoformat()
                                                    break
                                        except Exception:
                                            logging.debug("agent: on_tool_end update failed", exc_info=True)
                                
                                # Capture final state from chain end events
                                elif event_type == "on_chain_end" and event_name == "LangGraph":
                                    # This is the final result from the agent graph
                                    output_data = event.get("data", {}).get("output")
                                    if output_data:
                                        result = output_data
                                        logging.debug(f"Captured final agent result at chain end")
                            
                            logging.info(f"Agent streaming completed for session {state.session_id} - received {event_count} events, {token_count} tokens")
                            logging.info(f"Event types seen: {sorted(event_types_seen)}")
                            break # Break retry loop on success
                        except Exception as e:
                            error_str = str(e)
                            error_type = type(e).__name__
                            # Check for network/protocol errors that should be retried
                            is_network_error = any(kw in error_str for kw in [
                                "ReadError", 
                                "ConnectError", 
                                "Timeout",
                                "RemoteProtocolError",
                                "incomplete chunked read",
                                "peer closed connection"
                            ]) or "RemoteProtocolError" in error_type
                            if attempt < 2 and is_network_error:
                                logging.warning(f"Network error (attempt {attempt+1}/3): {e}. Retrying...")
                                await asyncio.sleep(2 * (attempt + 1))
                            else:
                                raise
                                
                except Exception as e:
                    logging.exception(f"Agent execution failed after retries: {e}")
                    # A background RCA reads this to end with a partial report, not "complete".
                    # Never empty: a bare TimeoutError() would otherwise read as no error.
                    state.agent_error = f"{type(e).__name__}: {e}"[:500]
                    # Create error response message
                    error_msg = AIMessage(content=f"Error: {str(e)}\n\nTry a different approach.")
                    state.messages.append(error_msg)
                    await _record_routing(completed=False)
                    return state
                
                # Process result from streaming API - result contains messages from final values event
                # The new create_agent API returns a dict with 'messages' key
                # Messages are in order: input messages + new AI responses + tool calls + tool results + final response
                if result and 'messages' in result:
                    new_messages = result['messages']
                    # Filter out messages that were already in our input (agent_messages)
                    # Use message IDs to avoid duplicates, as message objects might not compare correctly
                    input_message_ids = {id(msg) for msg in agent_messages}
                    
                    for msg in new_messages:
                        # Only append messages that weren't in our input
                        if id(msg) not in input_message_ids:
                            state.messages.append(msg)
                elif result:
                    # Fallback: try to extract final message (shouldn't happen with new API)
                    logging.warning(f"Unexpected result format from create_agent: {type(result)}")
                    final_content = result.get('output', str(result))
                    final_ai_message = AIMessage(content=final_content)
                    state.messages.append(final_ai_message)
                else:
                    logging.warning("No final result received from agent streaming - messages may have been streamed directly")

                await _record_routing(completed=True)
                return state
                
            finally:   
                # ALWAYS cleanup terraform files after any deployment workflow (success or failure)
                # This prevents SSH key errors, conflicts, and reduces context size in future runs
                if isinstance(state.messages[-1], (HumanMessage, dict)):
                    last_msg_content = state.messages[-1].content if isinstance(state.messages[-1], HumanMessage) else state.messages[-1].get("content", "")
                else:
                    last_msg_content = str(state.messages[-1])
                    
                # Check if this was a deployment-related workflow
                if "deploy" in last_msg_content.lower() or "terraform" in last_msg_content.lower():
                    try:
                        self._cleanup_terraform_files(state.user_id, state.session_id)
                        
                    except Exception as cleanup_error:
                        logging.warning(f"Failed to cleanup terraform files: {cleanup_error}")
                        # Don't let cleanup errors break the flow
            
        except Exception as e:
            logging.exception(f"Error in agentic_tool_flow: {e}")
            
            # Still attempt cleanup on error
            try:
                self._cleanup_terraform_files(state.user_id if hasattr(state, 'user_id') else None)
                
            except Exception as cleanup_err:
                logging.debug(f"Cleanup error in error handler: {cleanup_err}", exc_info=True)
                
            raise
