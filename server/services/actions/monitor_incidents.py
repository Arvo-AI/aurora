"""What a monitor's verdict does. Every monitor: there is no setting.

A run that ends PROBLEM opens an ordinary incident with an ordinary RCA, the way
the previous Monitoring's checks did, so the incidents tab, the thread and the
routing all come from the path Aurora already has. While that incident is open,
a later PROBLEM run is added to it instead of opening another. A later OK run
closes it; no person has to. UNSURE changes nothing. Every later run is handed
what the monitor raised before and what each investigation found.

The link is action_runs.incident_id: the incident a run opened or was added to.
The run that opened it is marked (trigger_context "opened_incident"). An incident
is the monitor's own only when one of its runs opened it: one a run was merely
started from is never added to, shown to later runs or closed.

The monitors of one system (the system's own and those of its parts, monitor_parts.py) share an
open incident: the PROBLEM of one is added to the incident another of them has open, as an alert
would be, and starts no second investigation. Only the monitor that opened it closes it. If
another still has a problem then, its next PROBLEM opens a new one.

An OK does not close an incident that a real alert has been attached to: the
monitor's OK is about what the monitor watches, not about that alert.
"""
import json
import logging
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple

from services.actions.monitor_study import study_title
from services.actions.monitor_verdict import final_assistant_text, is_monitor, is_muted, notify_maker, parse_verdict
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize
from utils.run_identity import session_is_auroras

logger = logging.getLogger(__name__)

_LOG = "[MonitorIncidents]"

# How many of its incidents a later run is shown.
SHOWN = 3
_NAME_CHARS = 80
_ASKED_CHARS = 1000
_SAID_CHARS = 3000
_FOUND_CHARS = 1500

OPENED, ADDED, CLOSED = "opened", "added", "closed"

# The source_type of an incident a monitor opens: what tells it apart from one a person declared.
MONITOR_SOURCE = "monitor"

# On the run that opened an incident (action_runs.trigger_context).
_OPENER = "opened_incident"
_IS_OPENER = "trigger_context->>'%s' = 'true'" % _OPENER


# --- what the investigation is handed ----------------------------------------------------------

def incident_title(name: str, summary: Optional[str]) -> str:
    # The title is the one field the Slack routing prompt always carries, so it says what is wrong.
    return "Aurora monitor: %s: %s" % (name[:_NAME_CHARS], summary or "found a problem")


def incident_description(action: Dict[str, Any], summary: Optional[str], said: Optional[str]) -> str:
    lines = [
        "One of Aurora's monitors found a problem. No person or alert reported this.",
        "",
        "Monitor: %s" % action["name"],
        "What it was asked to watch: %s" % (action.get("instructions") or "")[:_ASKED_CHARS],
        "What it said: %s" % (summary or "(no sentence given)"),
    ]
    if said:
        lines += ["", "Its last message:", said[-_SAID_CHARS:]]
    # Every monitor studies what it watches on its first run (services/actions/monitor_study.py).
    lines += ["", 'Its study of the thing is saved in memory as "%s".' % study_title(action)]
    lines += [
        "",
        "First confirm whether this is a real problem. In your conclusion, say that Aurora's monitor",
        "found it and what it saw. If nothing is wrong, say that plainly: the monitor reads your conclusion.",
    ]
    return "\n".join(lines)


# --- what a later run is handed ----------------------------------------------------------------

def _when(value: Any) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if hasattr(value, "strftime") else str(value or "unknown")


def _investigation(row: Dict[str, Any]) -> str:
    state = row.get("aurora_status")
    if state == "complete":
        found = (row.get("found") or "").strip()
        return "The investigation found: %s" % found[:_FOUND_CHARS] if found else "The investigation finished without a written report."
    if state == "error":
        return "The investigation did not finish."
    return "The investigation has not finished yet."


def later_lines(raised: Optional[List[Dict[str, Any]]]) -> List[str]:
    """The Incidents section of a run's prompt, or nothing when this monitor never raised one."""
    if not raised:
        return []
    lines = ["What this monitor raised before, newest first. Aurora investigated each one in full."]
    any_open = False
    for row in raised:
        runs = row.get("runs") or 1
        told = "reported by %d of your runs" % runs if runs != 1 else "reported by 1 of your runs"
        if row.get("status") in ("investigating", "analyzed"):
            any_open = True
            head = "Open since %s" % _when(row.get("started_at"))
        elif row.get("status") == "resolved":
            head = "Closed %s, opened %s" % (_when(row.get("resolved_at")), _when(row.get("started_at")))
        else:
            head = "No longer open, opened %s" % _when(row.get("started_at"))
        lines += ["- %s, %s: %s" % (head, told, row.get("title") or "(no title)"), "  " + _investigation(row)]
    lines.append("")
    if any_open:
        lines += [
            "One is open. Your verdict is still about what you see now, not about the incident:",
            "- What you raised is still there: end with PROBLEM. Your run is added to that incident and no new",
            "  one is opened.",
            "- What you raised is gone and nothing else is wrong: end with OK, even if you cannot tell what fixed",
            "  it or whether it could come back. That closes the incident; write what could come back in your document.",
        ]
    lines += [
        "If an investigation found nothing wrong, weigh that before you end with PROBLEM for the same reason again.",
        "Note what each investigation found in your document, so it stays with this monitor.",
    ]
    return lines


# --- storage -----------------------------------------------------------------------------------

@contextmanager
def _org_cursor(user_id: str, what: str):
    """Yield (cursor, conn, org_id) with the user's org set for row security."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix="%s:%s" % (_LOG, what))
        if not org_id:
            raise ValueError("no_org")
        yield cur, conn, org_id


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


_RAISED_SQL = """
    SELECT i.id, i.status, i.alert_title, i.started_at, i.resolved_at, i.aurora_status,
           i.aurora_summary, COUNT(r.id)
    FROM action_runs r JOIN incidents i ON i.id = r.incident_id
    WHERE r.action_id = %s AND r.org_id = %s AND i.org_id = %s
      AND EXISTS (SELECT 1 FROM action_runs o
                  WHERE o.action_id = r.action_id AND o.incident_id = i.id AND o.""" + _IS_OPENER + """)
    GROUP BY i.id ORDER BY i.started_at DESC LIMIT %s
"""


def raised(user_id: str, action_id: str) -> List[Dict[str, Any]]:
    """The last few incidents this monitor opened, newest first, with how many of its runs reported each."""
    with _org_cursor(user_id, "raised") as (cur, _conn, org_id):
        cur.execute(_RAISED_SQL, (action_id, org_id, org_id, SHOWN))
        return [
            {"id": str(r[0]), "status": r[1], "title": r[2], "started_at": r[3], "resolved_at": r[4],
             "aurora_status": r[5], "found": r[6], "runs": r[7]}
            for r in cur.fetchall()
        ]


# The last column: the system this monitor belongs to, itself included. NULL for one a person made.
_RUN_SQL = """
    SELECT a.name, a.instructions, a.trigger_config, s.messages,
           (SELECT COALESCE(m.parent_id, m.action_id) FROM auto_monitors m
            WHERE m.action_id = a.id AND m.org_id = a.org_id AND m.kind = 'monitor')
    FROM action_runs r
    JOIN actions a ON a.id = r.action_id
    LEFT JOIN chat_sessions s ON s.id = r.chat_session_id
    WHERE r.id = %s AND r.action_id = %s AND r.org_id = %s
"""

_OPEN_SQL = """
    SELECT i.id, i.status
    FROM action_runs r JOIN incidents i ON i.id = r.incident_id
    WHERE r.action_id = %s AND r.org_id = %s AND i.org_id = %s
      AND r.""" + _IS_OPENER + """
      AND i.status IN ('investigating', 'analyzed')
    ORDER BY i.started_at DESC LIMIT 1
"""


# The incident any monitor of a system opened, for one of them that has none of its own open.
_OPEN_IN_SYSTEM_SQL = """
    SELECT i.id, i.status
    FROM auto_monitors m JOIN action_runs r ON r.action_id = m.action_id AND r.org_id = m.org_id
    JOIN incidents i ON i.id = r.incident_id AND i.org_id = m.org_id
    WHERE m.org_id = %s AND m.kind = 'monitor' AND (m.action_id = %s OR m.parent_id = %s)
      AND r.""" + _IS_OPENER + """
      AND i.status IN ('investigating', 'analyzed')
    ORDER BY i.started_at DESC LIMIT 1
"""

_MONITOR_OF_SQL = """
    SELECT a.id, a.name, a.instructions, a.created_by, u.name, u.email,
           u.slack_team_id, u.slack_user_id, a.trigger_config
    FROM action_runs r
    JOIN actions a ON a.id = r.action_id AND a.org_id = r.org_id
    LEFT JOIN users u ON u.id = a.created_by AND u.org_id = a.org_id
    WHERE r.incident_id = %s AND r.""" + _IS_OPENER + """
    LIMIT 1
"""


def monitor_of(cur, incident_id: str) -> Optional[Dict[str, Any]]:
    """The monitor that opened this incident and who made it, or None.

    None for an incident an alert or a person opened, and for one a monitor run
    was only added to. cur must already have the incident's org set (row security).
    A maker who has left the org is not named, and has no Slack account to be sent to.
    """
    cur.execute(_MONITOR_OF_SQL, (incident_id,))
    row = cur.fetchone()
    if not row:
        return None
    config = _json(row[8]) or {}
    return {
        "action_id": str(row[0]),
        "name": row[1],
        "instructions": row[2] or "",
        "maker_id": row[3],
        # Empty when they have no name: their email is not shown to anyone.
        "maker_name": row[4] or "",
        # What _slack_id (text_routing.py) needs to find the maker's Slack account.
        "maker_email": row[5] or "",
        "maker_slack_team_id": row[6] or "",
        "maker_slack_user_id": row[7] or "",
        # The monitor's option: which Slack direct messages the person who set it up gets.
        "notify_maker": notify_maker(config),
    }


def _open_incident(cur, org_id: str, action_id: str) -> Optional[Tuple[str, str]]:
    """(id, status) of the open incident this monitor opened, or None."""
    cur.execute(_OPEN_SQL, (action_id, org_id, org_id))
    row = cur.fetchone()
    return (str(row[0]), row[1]) if row else None


def _open_in_system(cur, org_id: str, system: Optional[str]) -> Optional[Tuple[str, str]]:
    """The same for any monitor of this system. None for a monitor a person made, which belongs to none."""
    if not system:
        return None
    cur.execute(_OPEN_IN_SYSTEM_SQL, (org_id, system, system))
    row = cur.fetchone()
    return (str(row[0]), row[1]) if row else None


def _add_finding(cur, org_id: str, user_id: str, action: Dict[str, Any], incident_id: str,
                 summary: Optional[str], said: Optional[str]) -> None:
    """Put what another monitor of the system found on the open incident, as a correlated alert is: on its page, and
    handed to an investigation that is still going. Once for each monitor, not on every run that says it again."""
    from services.correlation.alert_correlator import CorrelationResult, handle_correlated_alert

    cur.execute("SELECT 1 FROM incident_alerts WHERE incident_id = %s AND source_type = %s AND alert_metadata->>'action_id' = %s",
                (incident_id, MONITOR_SOURCE, action["id"]))
    if cur.fetchone():
        return
    title = incident_title(action["name"], summary)
    handle_correlated_alert(
        cur, user_id, incident_id, MONITOR_SOURCE,
        0,  # no row of an alert table stands behind it
        title, action["name"], "medium",
        CorrelationResult(is_correlated=True, incident_id=incident_id, score=1.0, strategy="same_system"),
        {"action_id": action["id"]},
        {"title": title, "details": incident_description(action, summary, said)},
        org_id=org_id,
    )


def _one_at_a_time(cur, action_id: str) -> None:
    # Held until this transaction ends, so two runs of one monitor that finish
    # together cannot both find nothing open and open two incidents. For the
    # monitors of one system this is the system's id, so that holds between them too.
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("monitor-incident:%s" % action_id,))


# --- acting on a verdict -----------------------------------------------------------------------

def _raise(user_id: str, action: Dict[str, Any], run_id: str, session_id: Optional[str],
           summary: Optional[str], said: Optional[str]) -> Optional[Tuple[str, str]]:
    """Add this run to the monitor's open incident, or open one and start its RCA."""
    from chat.backend.agent.tools.trigger_rca_tool import trigger_rca

    with _org_cursor(user_id, "raise") as (cur, conn, org_id):
        system = action.get("system")
        _one_at_a_time(cur, system or action["id"])
        found = _open_incident(cur, org_id, action["id"])
        others = None if found else _open_in_system(cur, org_id, system)
        if others:
            _add_finding(cur, org_id, user_id, action, others[0], summary, said)
            found = others
        if found:
            what, incident_id = ADDED, found[0]
            cur.execute(
                "UPDATE incidents SET updated_at = CURRENT_TIMESTAMP WHERE id = %s AND org_id = %s",
                (incident_id, org_id),
            )
        else:
            result = json.loads(trigger_rca(
                issue_description=incident_description(action, summary, said),
                title=incident_title(action["name"], summary),
                severity="medium",
                user_id=user_id,
                session_id=session_id,
                expected_org_id=org_id,
                source_type=MONITOR_SOURCE,
                by_aurora=session_is_auroras(cur, session_id),
                # Stable, so a retry of this run finds the incident it already opened.
                dedupe_key="monitor-run:%s" % run_id,
            ))
            incident_id = result.get("incident_id") if isinstance(result, dict) else None
            if not incident_id:
                # Rate limit or a failed start: nothing is open, so the next PROBLEM run tries again.
                logger.warning("%s No incident opened for monitor %s: %s", _LOG,
                               sanitize(action["id"]), sanitize(str(result)[:200]))
                return None
            what, incident_id = OPENED, str(incident_id)
        cur.execute(
            "UPDATE action_runs SET incident_id = %s WHERE id = %s AND org_id = %s",
            (incident_id, run_id, org_id),
        )
        if what == OPENED:
            # What makes the incident this monitor's own (_OPEN_SQL, _RAISED_SQL).
            cur.execute(
                "UPDATE action_runs SET trigger_context = COALESCE(trigger_context, '{}'::jsonb) || %s::jsonb "
                "WHERE id = %s AND org_id = %s",
                (json.dumps({_OPENER: True}), run_id, org_id),
            )
        conn.commit()
    logger.info("%s Monitor %s: run %s incident %s", _LOG, sanitize(action["id"]), what, sanitize(incident_id))
    if what == OPENED:
        try:
            from utils.notifications import monitor_notice
            monitor_notice.found(user_id, incident_id, summary)
        except Exception:
            logger.exception("%s Could not tell anyone that monitor %s found a problem", _LOG, sanitize(action["id"]))
    return what, incident_id


def _close(user_id: str, action_id: str, run_id: str, system: Optional[str] = None) -> Optional[str]:
    """Close the incident this monitor has open, if any. Returns its id.

    Not when an alert is attached to it. An incident a monitor opens has none of
    its own, so one that is there was put there by the alert correlator or the
    recurrence fold: a real alert (Datadog, PagerDuty, ...) that may still be
    firing. A person, or that alert's own path, closes it. What another monitor
    of the same system added (_add_finding) is no such alert.
    """
    with _org_cursor(user_id, "close") as (cur, conn, org_id):
        incident_id = _close_in(cur, org_id, user_id, action_id, run_id, system)
        conn.commit()
    if not incident_id:
        return None
    announce_closed(user_id, org_id, incident_id)
    logger.info("%s Monitor %s: run closed incident %s", _LOG, sanitize(action_id), sanitize(incident_id))
    return incident_id


def _close_in(cur, org_id: str, user_id: str, action_id: str, run_id: str, system: Optional[str] = None) -> Optional[str]:
    """The same, in the caller's transaction and without its commit."""
    _one_at_a_time(cur, system or action_id)
    found = _open_incident(cur, org_id, action_id)
    if not found:
        return None
    incident_id, was = found
    cur.execute("SELECT 1 FROM incident_alerts WHERE incident_id = %s AND source_type <> %s LIMIT 1",
                (incident_id, MONITOR_SOURCE))
    if cur.fetchone():
        logger.info("%s Monitor %s said OK; incident %s has an alert attached and stays open",
                    _LOG, sanitize(action_id), sanitize(incident_id))
        return None
    # An investigation still running keeps going; its report lands on the closed incident.
    cur.execute(
        """UPDATE incidents
           SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
           WHERE id = %s AND org_id = %s AND status IN ('investigating', 'analyzed')""",
        (incident_id, org_id),
    )
    cur.execute(
        """INSERT INTO incident_lifecycle_events
           (incident_id, user_id, org_id, event_type, previous_value, new_value, metadata)
           VALUES (%s, %s, %s, 'resolved', %s, 'resolved', %s)""",
        (incident_id, user_id, org_id, was,
         json.dumps({"by": "monitor", "action_id": action_id, "run_id": run_id})),
    )
    return incident_id


def announce_closed(user_id: str, org_id: str, incident_id: str) -> None:
    """Tell open pages that the incident closed, once that is committed. Never raises."""
    try:
        from routes.incidents_sse import broadcast_incident_update_to_user_connections
        broadcast_incident_update_to_user_connections(
            user_id, {"type": "incident_update", "incident_id": incident_id, "source": "monitor"}, org_id=org_id,
        )
    except Exception:
        logger.debug("%s Could not announce that incident %s closed", _LOG, sanitize(incident_id), exc_info=True)


def close_for_deleted(cur, org_id: str, user_id: str, action_id: str, system: Optional[str] = None) -> Optional[str]:
    """Close the incident a monitor has open, before the monitor is deleted: its runs are what link the two.

    In the caller's transaction, so a delete that fails leaves the incident open. The caller commits,
    then calls announce_closed with the id this returns.
    """
    return _close_in(cur, org_id, user_id, action_id, "", system)


def after_run(user_id: str, action_id: str, run_id: str,
              session_id: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """Act on the verdict of a monitor run that just finished. Never raises.

    Returns ("opened" | "added" | "closed", incident id), or None when nothing changed.
    """
    try:
        with _org_cursor(user_id, "run") as (cur, _conn, org_id):
            cur.execute(_RUN_SQL, (run_id, action_id, org_id))
            row = cur.fetchone()
        if not row:
            return None
        config = _json(row[2])
        if not is_monitor(config):
            return None
        action = {"id": action_id, "name": row[0], "instructions": row[1], "trigger_config": config,
                  "system": str(row[4]) if row[4] else None}
        said = final_assistant_text(_json(row[3]))
        verdict, summary = parse_verdict(said)
        if verdict == "problem":
            if is_muted(config):
                return None
            return _raise(user_id, action, run_id, session_id, summary, said)
        if verdict == "ok":
            closed = _close(user_id, action_id, run_id, action["system"])
            return (CLOSED, closed) if closed else None
        return None
    except Exception:
        logger.exception("%s Could not act on the verdict of run %s", _LOG, sanitize(run_id))
        return None
