"""A person deleted a monitor: Aurora is told, in its memory.

Deleting is not a ban. The monitor stops, and one line goes into a memory
entry that whoever writes monitors next reads first (the Monitoring Coverage
Scan). What to do about it is Aurora's call: a monitor a person deleted may be
written again when it is needed.

The entry is written here and nowhere else. The scan is told to read it and
may write no entry but its own, so a scan cannot reword or drop these lines.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)

MEMORY_CATEGORY = "infrastructure"
MEMORY_TITLE = "Deleted Monitors"
_DESCRIPTION = (
    "monitors people deleted from the Monitoring page or in chat, with who and when: "
    "context for deciding what to watch, not a ban"
)
_MAX_TITLE = 120
_MAX_WATCHED = 300
_MAX_REASON = 200


def _one_line(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def _who(user_id: str) -> str:
    """The person's name. Never their email: this line is read by every later session."""
    try:
        from utils.db.connection_pool import db_pool

        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT NULLIF(TRIM(name), '') FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
        return _one_line(row[0], 80) if row and row[0] else "A person"
    except Exception:
        logger.debug("[DetectionDeletions] Could not read who deleted a monitor", exc_info=True)
        return "A person"


def line(who: str, kind: str, title: str, name: str = "", system: str = "", watched: str = "",
         reason: str = "", on: Optional[datetime] = None) -> str:
    """The line written for one deletion. *kind* is 'monitor' or 'question'."""
    day = (on or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    said = '- %s: %s deleted the %s "%s"' % (day, who, kind, _one_line(title or name, _MAX_TITLE))
    details = []
    if name and name != title:
        details.append("name `%s`" % _one_line(name, _MAX_TITLE))
    if system:
        details.append("on %s" % _one_line(system, _MAX_TITLE))
    if details:
        said += " (%s)" % ", ".join(details)
    said += "."
    if watched:
        said += " It watched: %s" % _one_line(watched, _MAX_WATCHED)
        said += "" if said.endswith((".", "?", "!")) else "."
    if reason:
        said += " Reason given: %s" % _one_line(reason, _MAX_REASON)
        said += "" if said.endswith((".", "?", "!")) else "."
    return said


def note(user_id: str, kind: str, title: str, name: str = "", system: str = "", watched: str = "",
         reason: str = "") -> bool:
    """Tell Aurora's memory that *user_id* deleted this monitor. True when it was written.

    Called after the delete is committed. Never raises: a monitor that is
    deleted stays deleted whether or not the note could be written.
    """
    try:
        from chat.backend.agent.tools.memory_tool import append_to_memory

        answer = append_to_memory(
            category=MEMORY_CATEGORY, title=MEMORY_TITLE,
            content=line(_who(user_id), kind, title, name=name, system=system, watched=watched, reason=reason),
            description=_DESCRIPTION, user_id=user_id, system=True,
        )
        written = _status(answer) == "ok"
        if not written:
            logger.warning("[DetectionDeletions] The deletion was not noted in memory: %s", answer)
        return written
    except Exception:
        logger.exception("[DetectionDeletions] Could not note a deletion in memory")
        return False


def note_monitor(user_id: str, monitor: dict) -> None:
    """The same note for a monitor that is an Action, where the alert scan would otherwise make it again."""
    from services.actions.alert_scan_action import is_on
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            scans = is_on(cur, set_rls_context(cur, conn, user_id, log_prefix="[DetectionDeletions]"))
    except Exception:
        logger.exception("[DetectionDeletions] Could not tell whether to note a deletion")
        return
    if scans:
        note(user_id, "monitor", monitor["name"], watched=monitor["instructions"])


def note_check(user_id: str, name: str, reason: str = "") -> bool:
    """The same note for a check known only by its name (a Stop pressed in Slack).

    What it watched is read back from its record, which a delete keeps.
    """
    try:
        from utils.auth.stateless_auth import set_rls_context
        from utils.db.connection_pool import db_pool

        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(cur, conn, user_id, log_prefix="[DetectionDeletions]")
            if not org_id:
                return False
            cur.execute(
                "SELECT title, asset, prediction FROM detection_checks WHERE org_id = %s AND name = %s",
                (org_id, name),
            )
            row = cur.fetchone()
    except Exception:
        logger.exception("[DetectionDeletions] Could not read a deleted monitor")
        return False
    if row is None:
        return False
    return note(user_id, "monitor", row[0] or name, name=name, system=row[1], watched=row[2], reason=reason)


def _status(answer: str) -> str:
    """The "status" of a memory tool's JSON answer, or ''."""
    try:
        parsed = json.loads(answer)
    except (TypeError, ValueError):
        return ""
    return str(parsed.get("status") or "") if isinstance(parsed, dict) else ""
