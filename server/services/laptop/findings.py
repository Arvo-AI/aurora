"""Finished investigations a laptop has not been told about yet.

The CLI asks for these and shows each one once, inside the engineer's coding
agent. Nothing is pushed: a finding waits here until a laptop it is for asks.
Who it is for is settled per incident (services/laptop/finding_routes.py): the
people the incident concerns, or everyone when nobody was chosen.

What counts as worth telling is decided upstream. An incident exists only
because a check Aurora trusts failed, an alert arrived, or a person asked; this
module adds no bar of its own.
"""

import logging
from typing import Any, Dict, List

from services.laptop.accounts import frontend_url
from services.laptop.finding_routes import HOLD_SECONDS
from services.laptop.store import Install, org_cursor

logger = logging.getLogger(__name__)

MAX_PER_FETCH = 5
# A coding-agent hook may print about 10,000 characters; leave room for several.
_MAX_SUMMARY_CHARS = 3500


def _summary(text: Any) -> str:
    text = (text or "").strip() if isinstance(text, str) else ""
    if len(text) <= _MAX_SUMMARY_CHARS:
        return text
    return text[:_MAX_SUMMARY_CHARS].rstrip() + "\n[cut: the full report is at the link]"


def pending(install: Install) -> List[Dict[str, Any]]:
    """Completed investigations for this laptop's owner since it was connected, oldest first."""
    with org_cursor(install.user_id, install.org_id) as cur:
        cur.execute(
            """SELECT i.id, i.alert_title, i.alert_service, i.severity, i.aurora_summary,
                      i.analyzed_at, i.created_at
               FROM incidents i
               WHERE i.org_id = %s
                 AND i.aurora_status = 'complete'
                 AND i.rca_unfinished_reason IS NULL
                 AND i.status <> 'merged'
                 AND COALESCE(i.aurora_summary, '') <> ''
                 AND i.created_at >= (
                     SELECT (l.created_at AT TIME ZONE 'UTC') FROM laptop_installs l WHERE l.id = %s
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM laptop_deliveries d
                     WHERE d.install_id = %s AND d.incident_id = i.id
                 )
                 AND (
                     -- Settled: for everyone (no names), or this laptop's owner is named.
                     EXISTS (
                         SELECT 1 FROM laptop_finding_routes r
                         WHERE r.incident_id = i.id AND r.decided_at IS NOT NULL
                           AND (r.user_ids IS NULL OR %s = ANY(r.user_ids))
                     )
                     -- Not settled in time: for everyone, as before there was a choice.
                     OR (
                         NOT EXISTS (
                             SELECT 1 FROM laptop_finding_routes r
                             WHERE r.incident_id = i.id AND r.decided_at IS NOT NULL
                         )
                         AND GREATEST(COALESCE(i.analyzed_at, i.created_at), i.updated_at)
                             <= (NOW() AT TIME ZONE 'UTC') - %s * INTERVAL '1 second'
                     )
                 )
               ORDER BY COALESCE(i.analyzed_at, i.created_at)
               LIMIT %s""",
            (install.org_id, install.id, install.id, install.user_id, HOLD_SECONDS, MAX_PER_FETCH),
        )
        rows = cur.fetchall()
    base = frontend_url()
    return [{
        "id": str(row[0]),
        "title": row[1] or "Incident",
        "service": row[2] or "",
        "severity": row[3] or "",
        "summary": _summary(row[4]),
        "analyzed_at": row[5].isoformat() if row[5] else None,
        "created_at": row[6].isoformat() if row[6] else None,
        "url": "%s/incidents/%s" % (base, row[0]),
    } for row in rows]


def acknowledge(install: Install, incident_ids: List[str]) -> int:
    """Record that this laptop has shown these findings. Returns how many were new."""
    ids = [i for i in incident_ids if isinstance(i, str) and 30 <= len(i) <= 40][:50]
    if not ids:
        return 0
    with org_cursor(install.user_id, install.org_id) as cur:
        cur.execute(
            """INSERT INTO laptop_deliveries (install_id, org_id, incident_id)
               SELECT %s, %s, i.id FROM incidents i
               WHERE i.org_id = %s AND i.id::text = ANY(%s)
               ON CONFLICT DO NOTHING""",
            (install.id, install.org_id, install.org_id, ids),
        )
        return cur.rowcount
