"""Output redaction (Hook 1) for a single tool result.

Kept apart from ``chat/backend/agent/tools/cloud_tools.py`` so that tool
wrappers which do not go through ``with_completion_notification`` (the custom
MCP dispatcher) apply the same scrub and emit the same audit events, without
importing that module.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

from utils.security.audit_events import emit_redaction_event
from utils.security.config import config as _guardrails_config
from utils.security.output_redaction import redact

logger = logging.getLogger(__name__)


def redact_tool_output(
    tool_name: str,
    text: str,
    user_id: Optional[str],
    session_id: Optional[str],
) -> str:
    """Strip secrets from one tool result before it is fanned out.

    The returned string is what must flow to both the WebSocket completion
    event and the ``ToolMessage.content`` the next LLM turn sees, so both
    carry the same redacted copy. Fail-open via the engine; gated by
    ``GUARDRAILS_ENABLED``.
    """
    if not text or not _guardrails_config.enabled:
        return text
    t0 = time.perf_counter()
    redacted, findings = redact(text)
    if not findings:
        return text
    latency_ms = (time.perf_counter() - t0) * 1000.0
    # Emit per-call scan latency only on the first finding in the batch;
    # remaining events carry latency_ms=0 so a dashboard summing the field
    # reflects actual scan cost rather than N*cost for N findings.
    for idx, f in enumerate(findings):
        try:
            emit_redaction_event(
                user_id=user_id or "",
                session_id=session_id or "",
                rule_id=f.rule_id,
                value_hash=f.value_hash,
                location="tool_completion",
                tool=tool_name,
                latency_ms=latency_ms if idx == 0 else 0.0,
            )
        except Exception as audit_err:
            logger.warning(
                "output-redaction audit emit failed for %s tool_completion: %s",
                tool_name,
                audit_err,
            )
    return redacted
