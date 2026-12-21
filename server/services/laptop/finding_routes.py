"""Whose laptops are told about a finished investigation.

Without a choice, every laptop of the organization gets the finding. With two
or more people to choose between, the choice goes to the routing run that
already decides which team channels hear about an incident
(``utils.notifications.team_routing``): it is shown the people who have a
laptop connected and names the ones the incident concerns.

A finding is never lost to that run. While the choice is open the finding is
held back from every laptop (``services.laptop.findings``); when the run ends,
never starts, or loses its worker without a choice on record, ``finish`` gives
it to everyone. A finding nobody settled within ``HOLD_SECONDS`` of the end of
its investigation goes to everyone too: what happened before there was a
choice.

The choice is kept in the database and not for a few hours in Redis: a laptop
that was closed overnight asks the next morning, and must get the same answer.
"""

import logging
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.notifications import notified

logger = logging.getLogger(__name__)

# How long a finding waits for a choice before it goes to every laptop.
HOLD_SECONDS = 600

_PEOPLE_SQL = """
    SELECT u.id, u.name, u.email, u.role, u.github_login, u.slack_team_id, u.slack_user_id
    FROM users u
    WHERE u.org_id = %s
      AND EXISTS (
          SELECT 1 FROM laptop_installs l
          WHERE l.org_id = u.org_id AND l.user_id = u.id AND l.status = 'active'
      )
    ORDER BY u.created_at, u.id
"""


@contextmanager
def _cursor(user_id: str, org_id: Optional[str] = None):
    """A cursor in *user_id*'s org (or *org_id*), or None when there is no such context."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        if set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix="[LaptopRouting]"):
            yield cur
            conn.commit()
        else:
            yield None


def _people(cursor, org_id: str) -> List[Dict[str, Any]]:
    """The people of *org_id* who have a laptop connected, longest in the org first."""
    cursor.execute(_PEOPLE_SQL, (org_id,))
    return [{
        "user_id": str(row[0]), "name": row[1] or "", "email": row[2] or "", "role": row[3] or "",
        "github_login": row[4] or "", "slack_team_id": row[5] or "", "slack_user_id": row[6] or "",
    } for row in cursor.fetchall()]


def _open_org(cursor, incident_id: Any) -> Optional[str]:
    """The org of the choice that is still open for *incident_id*, or None."""
    cursor.execute(
        "SELECT org_id FROM laptop_finding_routes WHERE incident_id = %s AND decided_at IS NULL",
        (str(incident_id),),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _record(org_id: str, incident_id: Any, people: List[Dict[str, Any]], by: str) -> None:
    """Put whose laptop is told on the incident's record (notified.py)."""
    notified.add(org_id, str(incident_id),
                 {"via": "laptop", "kind": "cause", "people": [p["user_id"] for p in people], "by": by})


def open_choice(user_id: str, org_id: str, incident_id: Any) -> bool:
    """Hold the incident's finding for the routing run. True when the run has a choice to make.

    False when there is nobody to choose between (no laptop, or one person's):
    the finding is then settled as "everyone" here. False as well when nothing
    could be recorded; the finding then goes to everyone once HOLD_SECONDS have
    passed. A caller that gets True must start the run or call ``finish``.
    """
    if not incident_id or not org_id:
        return False
    try:
        with _cursor(user_id, org_id) as cur:
            if cur is None:
                return False
            people = _people(cur, org_id)
            if not people:
                return False
            choose = len(people) >= 2
            cur.execute(
                """INSERT INTO laptop_finding_routes (incident_id, org_id, decided_at)
                   VALUES (%s, %s, CASE WHEN %s THEN NULL ELSE NOW() END)
                   ON CONFLICT (incident_id) DO NOTHING""",
                (str(incident_id), org_id, choose),
            )
            # A choice already on record (the incident was announced before) stands.
            held = cur.rowcount == 1
    except Exception:
        logger.exception("[LaptopRouting] Could not hold the finding of incident %s", incident_id)
        return False
    if held and not choose:
        _record(org_id, incident_id, people, "code")  # after the commit, so a rollback leaves no entry
    return choose and held


def is_open(user_id: str, incident_id: Any) -> bool:
    """Whether the finding of this incident waits on the routing run."""
    if not incident_id or not user_id:
        return False
    try:
        with _cursor(user_id) as cur:
            return cur is not None and _open_org(cur, incident_id) is not None
    except Exception:
        logger.warning("[LaptopRouting] Could not look for a held finding", exc_info=True)
        return False


def people_for(incident_id: Any, user_id: str) -> Optional[List[Dict[str, Any]]]:
    """The people whose laptops can be told, as the routing run sees them.

    None when no finding waits for the incident.
    """
    with _cursor(user_id) as cur:
        org_id = _open_org(cur, incident_id) if cur is not None else None
        if not org_id:
            return None
        people = _people(cur, org_id)
    from utils.notifications.text_routing import slack_channels_of

    channels = slack_channels_of(user_id, people)
    return [{
        "id": person["user_id"],
        "name": person["name"],
        "email": person["email"],
        "role": person["role"],
        "github_login": person["github_login"],
        "slack_channels": channels.get(person["user_id"], []),
    } for person in people]


def choose(incident_id: Any, user_id: str, person_ids: List[str]) -> Dict[str, Any]:
    """Settle the finding on these people's laptops. An empty list records "nobody".

    Nothing is settled when an id is not on the list: the answer names the ids
    that are not, so the run can correct itself.
    """
    with _cursor(user_id) as cur:
        org_id = _open_org(cur, incident_id) if cur is not None else None
        if not org_id:
            return {"error": "No finding is waiting for this incident."}
        people = {person["user_id"]: person for person in _people(cur, org_id)}
        wanted = list(dict.fromkeys(str(person_id) for person_id in person_ids or []))
        unknown = [person_id for person_id in wanted if person_id not in people]
        if unknown:
            return {
                "error": "Not on the list from list_laptop_recipients. Nothing was settled.",
                "unknown_ids": unknown,
            }
        cur.execute(
            "UPDATE laptop_finding_routes SET user_ids = %s, decided_at = NOW() "
            "WHERE incident_id = %s AND decided_at IS NULL",
            (wanted, str(incident_id)),
        )
        settled = cur.rowcount == 1
    if not settled:
        return {"error": "No finding is waiting for this incident."}
    _record(org_id, incident_id, [people[person_id] for person_id in wanted], "routing")
    logger.info("[LaptopRouting] Incident %s: finding to the laptops of %d of %d people",
                incident_id, len(wanted), len(people))
    return {
        "status": "ok",
        "told": [people[person_id]["name"] or people[person_id]["email"] for person_id in wanted],
    }


def finish(user_id: str, incident_id: Any) -> None:
    """The routing run is over. A finding nobody chose people for goes to every laptop."""
    if not incident_id or not user_id:
        return
    try:
        with _cursor(user_id) as cur:
            if cur is None:
                return
            org_id = _open_org(cur, incident_id)
            cur.execute(
                "UPDATE laptop_finding_routes SET user_ids = NULL, decided_at = NOW() "
                "WHERE incident_id = %s AND decided_at IS NULL",
                (str(incident_id),),
            )
            settled = cur.rowcount
            people = _people(cur, org_id) if settled and org_id else []
            if settled:
                logger.warning("[LaptopRouting] Incident %s: no choice was made, finding to every laptop",
                               incident_id)
    except Exception:
        logger.exception("[LaptopRouting] Could not finish the finding of incident %s", incident_id)
        return
    if people:
        _record(org_id, incident_id, people, "code")  # after the commit
