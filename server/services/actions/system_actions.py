"""
System Actions Seeding

Ensures built-in system actions exist for each org.
Called on first login / org creation.
"""

import json
import logging
from typing import Optional

from services.actions.postmortem_action import DEFAULT_POSTMORTEM_INSTRUCTIONS
from services.actions.alert_gap_action import DEFAULT_ALERT_GAP_INSTRUCTIONS
from services.actions.hpa_vpa_action import DEFAULT_HPA_VPA_INSTRUCTIONS
from services.actions.check_review_action import (
    DEFAULT_CHECK_REVIEW_INSTRUCTIONS,
    SYSTEM_KEY as CHECK_REVIEW_KEY,
)

from services.actions.coverage_scan_action import (
    DEFAULT_COVERAGE_SCAN_INSTRUCTIONS,
    SYSTEM_KEY as COVERAGE_SCAN_KEY,
)
from services.actions.alert_scan_action import DEFAULT_ALERT_SCAN_INSTRUCTIONS, NAME as ALERT_SCAN_NAME, SYSTEM_KEY as ALERT_SCAN_KEY
from services.detection import MONITORING_ACTIONS, MONITORING_LEGACY, monitoring_version
from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)

DEFAULT_MEMORY_CONSOLIDATION_INSTRUCTIONS = """You are a memory maintenance agent. Review and consolidate the org memory bank.

Use your memory tools (list_memories, read_memory, write_memory, edit_memory, append_to_memory, delete_memory) to:
1. Review what exists (list_memories + read_memory on entries that look duplicated or stale)
2. Merge duplicates (write the merged content to the better entry, delete the other)
3. Rewrite entries that need cleanup (edit_memory for surgical fixes, write_memory with overwrite for full rewrites)
4. Delete entries that are clearly stale or fully subsumed by another

GOALS:
- MERGE duplicates — if two entries cover the same topic, combine into one
- REMOVE stale entries — facts clearly outdated or contradicted by newer entries
- FIX formatting — ensure entries follow consistent structure
- DEDUPLICATE within entries — remove repeated paragraphs within a single entry
- CONVERT relative dates — "yesterday", "last week" → absolute dates where context allows

RULES:
- Be CONSERVATIVE — only act when confident the change improves things
- NEVER delete entries with unique, non-redundant information
- ALWAYS prefer merging over deleting
- Preserve all factual content during merges — don't lose information
- If unsure, leave the entry alone
- Use the updated_at timestamps from list_memories to judge staleness — bias toward keeping recently modified entries over older conflicting ones
- NEVER merge or delete postmortem entries — each one documents a unique incident. Only fix formatting within them.

INCIDENT INDEX GROOMING:
There is a special artifact — category "artifact", title "Incident Index" — that
is the recurrence engine's candidate map (it shows up in list_memories alongside
other artifacts). One compact line per incident, formatted
`- [INC <id> | <date> | <service> | <status>] <synopsis>`. It is appended to
deterministically after every incident, so it grows and needs grooming.
Read it with read_memory(category="artifact", title="Incident Index"), then use
edit_memory / write_memory(overwrite=true) to keep it lean:
- CLUSTER recurrences: collapse lines that are the same underlying incident/cause into a
  single line, appending a recurrence roll-up, e.g.
  `↳ recurrences: <id>, <id> (N total, last <date>)`. Keep the ROOT incident's line.
- MARK solved/closed groups so the recurrence agent can deprioritize them.
- TRIM stale entries: drop incidents older than ~90 days that have no recent recurrences.
- CAP the total at ~150 lines, keeping the most recent and the most frequently-recurring
  clusters. When over cap, drop the oldest non-recurring singletons first.
- PRESERVE the `INC <id>` token on every retained line — it is the join key back to the
  database; a line without it is useless. Never invent ids.
- One line per incident/cluster. No multi-paragraph entries here. This is the ONLY
  artifact you should reshape this aggressively — treat other artifacts as normal
  documents (formatting fixes only).
If the index is absent or already lean (≤ ~150 lines, no obvious duplicate clusters), leave it alone.

If the memory bank looks clean, just respond "DONE: no changes needed" without making any modifications."""

SYSTEM_ACTIONS = [
    {
        "system_key": "generate_postmortem",
        "name": "Generate Postmortem",
        "description": "Automatically generates a structured postmortem when an incident is resolved. Uses RCA data and connected communication tools (Slack) to gather context.",
        "trigger_type": "on_incident",
        "trigger_config": {"timing": "resolved"},
        "mode": "agent",
        "instructions": None,
    },
    {
        "system_key": "alert_gap_audit",
        "name": "Alert Gap Audit",
        "description": "Periodically audits your infrastructure for alerting gaps and opens PRs/MRs with well-crafted alert definitions following SRE best practices.",
        "trigger_type": "on_schedule",
        "trigger_config": {"interval_seconds": 604800},
        "mode": "agent",
        "enabled": False,
        "instructions": None,
    },
    {
        "system_key": "memory_consolidation",
        "name": "Memory Consolidation",
        "description": "Nightly review of org memory bank: merges duplicates, removes stale entries, fixes formatting, and ensures the memory index stays lean and accurate.",
        "trigger_type": "on_schedule",
        "trigger_config": {"interval_seconds": 86400},
        "mode": "agent",
        "instructions": None,
    },
    {
        "system_key": "hpa_vpa_rightsizing",
        # This name becomes the living-document artifact title, the chat session
        # title, and the text in Slack action notifications -- so it reads as a
        # document title and pairs with its sibling "Alert Gap Audit". "HPA/VPA"
        # is avoided deliberately: the slash reads badly as a title, and VPA is
        # not actually deployed in the target environment.
        "name": "Right-Sizing Audit",
        "description": "Periodically compares real CPU and memory usage against configured "
                       "requests, limits, and autoscaler bounds, and opens a PR per materially "
                       "mis-sized workload with a Slack card to review or dismiss.",
        "trigger_type": "on_schedule",
        "trigger_config": {"interval_seconds": 604800},
        # mode 'agent' is required, not stylistic: ModeAccessController strips
        # mcp_* tools in ask mode, which would kill PR creation outright.
        "mode": "agent",
        "enabled": False,
        "instructions": None,
    },
    {
        "system_key": CHECK_REVIEW_KEY,
        "name": "Check Review",
        "description": "Looks at the checks Aurora runs by itself that stopped being useful "
                       "(fired on nothing repeatedly, or error on every run) and fixes or "
                       "retires them. Runs only when there is one to look at.",
        # No schedule: the detection runner starts it when a check is waiting.
        "trigger_type": "manual",
        "trigger_config": {},
        # Saving a revised check is a write to Aurora's own store.
        "mode": "agent",
        "instructions": None,
    },
    {
        "system_key": COVERAGE_SCAN_KEY,
        "name": "Monitoring Coverage Scan",
        "description": "Looks at every asset in your connected infrastructure, finds what "
                       "nothing monitors, and adds a check Aurora runs itself for each blind "
                       "spot. Skips anything an existing alert already covers. Runs weekly and "
                       "when a new integration is connected.",
        "trigger_type": "on_schedule",
        "trigger_config": {"interval_seconds": 604800},
        # Ask: every command it runs is read-only. Saving checks and memory is a
        # write to Aurora's own store and stays available in ask mode.
        "mode": "ask",
        "instructions": None,
    },
    {
        "system_key": ALERT_SCAN_KEY,
        "name": ALERT_SCAN_NAME,
        "description": "Finds what nothing watches in your connected infrastructure and sets up an "
                       "alert for it, customer-facing services first. Mutes alerts that keep firing "
                       "while nobody acts. Runs weekly and when a new integration is connected.",
        "trigger_type": "on_schedule",
        "trigger_config": {"interval_seconds": 604800},
        "mode": "ask",
        # On only for an org created with it: one that was there before keeps what it has.
        "new_orgs_only": True,
        "instructions": None,
    },
]

# The built-ins that belong to legacy Monitoring. An install on another version
# does not seed them; rows an org already has are kept.
LEGACY_MONITORING_KEYS = (CHECK_REVIEW_KEY, COVERAGE_SCAN_KEY)
if monitoring_version() != MONITORING_LEGACY:
    SYSTEM_ACTIONS = [a for a in SYSTEM_ACTIONS if a["system_key"] not in LEGACY_MONITORING_KEYS]
if monitoring_version() != MONITORING_ACTIONS:
    SYSTEM_ACTIONS = [a for a in SYSTEM_ACTIONS if a["system_key"] != ALERT_SCAN_KEY]


_DEFAULT_INSTRUCTIONS = {
    "generate_postmortem": DEFAULT_POSTMORTEM_INSTRUCTIONS,
    "alert_gap_audit": DEFAULT_ALERT_GAP_INSTRUCTIONS,
    "hpa_vpa_rightsizing": DEFAULT_HPA_VPA_INSTRUCTIONS,
    "memory_consolidation": DEFAULT_MEMORY_CONSOLIDATION_INSTRUCTIONS,
    CHECK_REVIEW_KEY: DEFAULT_CHECK_REVIEW_INSTRUCTIONS,
    COVERAGE_SCAN_KEY: DEFAULT_COVERAGE_SCAN_INSTRUCTIONS,
    ALERT_SCAN_KEY: DEFAULT_ALERT_SCAN_INSTRUCTIONS,
}

# Fail fast at import if a SYSTEM_ACTIONS entry has no instructions. Deferring
# this to seeding time is far worse: _get_default_instructions runs inside the
# loop, so one unmapped key raises on every pass, gets swallowed by the except
# in seed_system_actions, and silently stops ALL system actions from seeding for
# every org that lacks them.
# Raise rather than assert: `python -O` strips assert statements, which would
# silently disable exactly the check that keeps a missing key from breaking
# seeding for every org.
_missing_instructions = {a["system_key"] for a in SYSTEM_ACTIONS} - set(_DEFAULT_INSTRUCTIONS)
if _missing_instructions:
    raise RuntimeError(
        f"SYSTEM_ACTIONS entries missing default instructions: {_missing_instructions}"
    )


def _get_default_instructions(system_key: str) -> str:
    """Resolve the default instructions for a given system action."""
    try:
        return _DEFAULT_INSTRUCTIONS[system_key]
    except KeyError:
        raise ValueError(f"Unknown system action: {system_key}") from None


def seed_system_actions_with_cursor(cur, org_id: str, creator: str) -> int:
    """Insert the org's missing built-in actions on *cur*. Returns how many were added.

    Sets the org on the connection first: ``actions`` has forced RLS, and a
    role that is neither superuser nor BYPASSRLS sees no rows and may insert
    none without it. The caller commits.
    """
    cur.execute("SET myapp.current_org_id = %s", (org_id,))
    created = 0
    for action_def in SYSTEM_ACTIONS:
        key = action_def["system_key"]
        try:
            instructions = _get_default_instructions(key)
        except ValueError:
            # Skip only the broken entry. Letting this propagate would
            # abort the whole loop and leave the remaining system
            # actions unseeded for this org.
            logger.exception("[SystemActions] No default instructions for '%s'; skipping", key)
            continue

        cur.execute(
            "SELECT id FROM actions WHERE org_id = %s AND system_key = %s",
            (org_id, key),
        )
        if cur.fetchone():
            # A built-in nobody edited follows the code. One that was
            # edited (instructions != default_instructions) is left alone.
            cur.execute(
                """UPDATE actions
                   SET instructions = %s, default_instructions = %s
                   WHERE org_id = %s AND system_key = %s
                     AND instructions = default_instructions
                     AND default_instructions IS DISTINCT FROM %s""",
                (instructions, instructions, org_id, key, instructions),
            )
            continue

        enabled = action_def.get("enabled", True)
        if action_def.get("new_orgs_only"):
            # Its creator too: someone here before can move what they have into an organization made now.
            cur.execute("SELECT 1 FROM organizations o JOIN users u ON u.id = o.created_by WHERE o.id = %s "
                        "AND LEAST(o.created_at, u.created_at) > NOW() - INTERVAL '1 hour'", (org_id,))
            enabled = cur.fetchone() is not None
        cur.execute(
            """INSERT INTO actions
               (org_id, created_by, name, description, instructions,
                trigger_type, trigger_config, mode, enabled,
                is_system, system_key, default_instructions)
               VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, true, %s, %s)""",
            (
                org_id,
                creator,
                action_def["name"],
                action_def["description"],
                instructions,
                action_def["trigger_type"],
                json.dumps(action_def["trigger_config"]),
                action_def["mode"],
                enabled,
                key,
                instructions,
            ),
        )
        created += 1
        logger.info("[SystemActions] Seeded '%s' for org %s", key, org_id)
    return created


def seed_system_actions(org_id: str, user_id: Optional[str] = None) -> int:
    """Ensure all system actions exist for an org.

    Returns the number of actions newly created (0 when the transaction fails).
    """
    created = 0
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                created = seed_system_actions_with_cursor(cur, org_id, user_id or "system")
            conn.commit()
    except Exception:
        logger.exception("[SystemActions] Failed to seed actions for org %s", org_id)
        # Nothing was committed: rows inserted before the failure are rolled back.
        created = 0

    return created
