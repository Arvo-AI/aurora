"""On/off switches for the RCA token-saving changes.

Each switch is an environment variable, on when set to ``true``: the Compose
files, the Helm chart and ``.env.example`` set all three. A run can
carry its own value for a switch in its trigger metadata, so two runs of one
alert can be compared on the same deployment. Trigger metadata is built by the
server, never by a client.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Mapping, Optional

# Leaves out what an investigation never uses: a skill sent twice, reporting
# tools, full summaries in incident lists, indented JSON.
TRIMS = "RCA_TRIMS"
# Past incidents and memories for the alert's services, in place of the whole memory index.
GRAPH_CONTEXT = "RCA_GRAPH_CONTEXT"
# Keeps an investigation's calls under the size at which its model is billed at a
# multiple of its rate: old tool results are cleared before it, and a long tool
# output is cut to fit before it is summarized. Where clearing cannot bring a
# request down far enough (the fixed prompt and the newest results alone are too
# large), nothing is cleared and the call is sent as it is.
UNDER_PRICE_STEP = "RCA_UNDER_PRICE_STEP"

SWITCHES = (TRIMS, GRAPH_CONTEXT, UNDER_PRICE_STEP)

REPLAY_KEY = "replay"


def replay_info(trigger_metadata: Optional[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """The marker of a run started to compare switch values, else None."""
    info = (trigger_metadata or {}).get(REPLAY_KEY)
    return info if isinstance(info, Mapping) else None


def rca_switch(name: str, trigger_metadata: Optional[Mapping[str, Any]] = None) -> bool:
    """Whether switch ``name`` is on for this run."""
    info = replay_info(trigger_metadata)
    if info is not None:
        overrides = info.get("switches")
        if isinstance(overrides, Mapping) and name in overrides:
            return overrides[name] is True
    return os.getenv(name, "false").strip().lower() == "true"


def rca_switch_for_state(name: str, state: Any) -> bool:
    """``rca_switch`` for an agent ``State`` (or None)."""
    rca_context = getattr(state, "rca_context", None) or {}
    return rca_switch(name, rca_context.get("trigger_metadata"))


def investigation_switch(name: str, state: Any = None) -> bool:
    """Whether ``name`` is on and this run is an alert investigation.

    A question asked in Slack or Teams also runs with an RCA context; the
    changes behind these switches are not meant for it. ``state`` defaults to
    the run the calling tool is part of.
    """
    try:
        if state is None:
            from utils.cloud.cloud_utils import get_state_context
            state = get_state_context()
        if state is None:
            return False
        from chat.backend.agent.routing.planner import is_alert_investigation
        return is_alert_investigation(state) and rca_switch_for_state(name, state)
    except Exception:
        # A switch that cannot be read is off: the run behaves as it always has
        logging.getLogger(__name__).warning("Could not read switch %s; treating it as off", name, exc_info=True)
        return False
