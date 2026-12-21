"""Who was told about an incident: one entry per message, kept on incidents.notified.

An entry is {"at", "via", "kind", "channel_id", "ts", "people", "by"}:
  via     dm, slack, text or laptop
  kind    opened (the problem was found) or cause (the RCA concluded)
  people  Aurora user ids, or Slack ids for people with no Aurora account
  by      code, or routing (the routing agent chose)
No phone number and no message text is stored.

Neither function raises: a failed record must never stop a message.
"""
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List

from utils.auth.stateless_auth import _set_org_rls
from utils.db.connection_pool import db_pool

logger = logging.getLogger(__name__)

_FIELDS = ("at", "via", "kind", "channel_id", "ts", "people", "by")


def add(org_id: str, incident_id: str, entry: Dict[str, Any]) -> bool:
    """Append one entry. Returns whether it was saved."""
    try:
        row = {key: entry.get(key) for key in _FIELDS}
        row["at"] = row["at"] or datetime.now(timezone.utc).isoformat()
        row["people"] = list(row["people"] or [])
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            _set_org_rls(cur, org_id)
            # One statement, so two senders finishing together both land.
            cur.execute(
                "UPDATE incidents SET notified = COALESCE(notified, '[]'::jsonb) || %s::jsonb "
                "WHERE id = %s AND org_id = %s",
                (json.dumps([row]), incident_id, org_id),
            )
            conn.commit()
            return cur.rowcount == 1
    except Exception:
        logger.warning("[Notified] Could not record a message for incident %s", incident_id, exc_info=True)
        return False


def entries(org_id: str, incident_id: str) -> List[Dict[str, Any]]:
    """Every entry for the incident, oldest first; [] when there are none or the read fails."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            _set_org_rls(cur, org_id)
            cur.execute("SELECT notified FROM incidents WHERE id = %s AND org_id = %s", (incident_id, org_id))
            found = cur.fetchone()
    except Exception:
        logger.warning("[Notified] Could not read who was told about incident %s", incident_id, exc_info=True)
        return []
    value = found[0] if found else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []
