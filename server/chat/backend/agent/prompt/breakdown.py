"""Size of each part of an investigation's fixed prompt.

Everything counted here is sent again on every model turn, so this is where a
per-turn saving shows. Sizes are characters (about four to a token). Only
lengths are returned: the text itself may hold customer data.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from typing import Any, Dict, Iterable

from .schema import PromptSegments

logger = logging.getLogger(__name__)


def _tool_schema_chars(tools: Iterable[Any]) -> int:
    from langchain_core.utils.function_calling import convert_to_openai_tool

    total = 0
    for tool in tools or ():
        try:
            total += len(json.dumps(convert_to_openai_tool(tool), default=str))
        except Exception:
            # A tool the converter cannot read: count what the model is told about it
            total += len(str(getattr(tool, "name", ""))) + len(str(getattr(tool, "description", "")))
    return total


def prompt_breakdown(
    segments: PromptSegments,
    tools: Iterable[Any],
    *,
    injected_memory_chars: int = 0,
) -> Dict[str, int]:
    """``{part: chars}`` for the tool schemas and every non-empty prompt segment.

    ``knowledge_base_memory`` holds the memory index followed by the memories
    chosen for this run; ``injected_memory_chars`` splits the two.
    """
    tools = list(tools or ())
    sizes: Dict[str, int] = {"tools": _tool_schema_chars(tools), "tool_count": len(tools)}
    from .composer import RCA_OMITTED_SEGMENTS
    omitted = RCA_OMITTED_SEGMENTS if getattr(segments, "is_rca_background", False) else ()
    for field in dataclasses.fields(segments):
        value = getattr(segments, field.name)
        if isinstance(value, str) and value and field.name not in omitted:
            sizes[field.name] = len(value)
    memory = sizes.pop("knowledge_base_memory", 0)
    if memory:
        injected = min(max(injected_memory_chars, 0), memory)
        sizes["memory_index"] = memory - injected
        if injected:
            sizes["memory_selected"] = injected
    return sizes


def log_prompt_breakdown(segments: PromptSegments, tools: Iterable[Any], *, injected_memory_chars: int = 0) -> None:
    """One INFO line with the breakdown. Never raises."""
    try:
        sizes = prompt_breakdown(segments, tools, injected_memory_chars=injected_memory_chars)
        logger.info("[RcaPrompt] fixed prompt sizes (chars): %s", json.dumps(sizes, sort_keys=True))
    except Exception:
        logger.debug("[RcaPrompt] could not measure the prompt", exc_info=True)
