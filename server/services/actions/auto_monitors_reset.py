"""Remove everything automatic monitors made, in every organization.

    python -m services.actions.auto_monitors_reset

Run it in the server container with AUTO_MONITORS_ENABLED off, so that nothing
new is made meanwhile. It shows what it will delete and asks for a yes.

In this order, because a monitor's runs are the only link to its incidents and
chats:
  1. the incidents these monitors opened, with their investigations. One that
     also has an alert from elsewhere is kept.
  2. the chats of their runs, and their saved studies.
  3. the monitors, which takes their runs and checks with them.
  4. the Slack setting's saved value, and the rows of auto_monitors, among them
     the names of monitors people made by hand and deleted.

Monitors people made are never touched. Slack messages, audit logs and usage
records stay: take a database snapshot first if the install must be restored
exactly.
"""
import sys
from typing import Any, Dict, List

from services.actions import auto_monitors

# Every monitor these runs made, with its name while it still exists. One that was deleted since
# has no runs left to lead to its incidents, but its chats and its study are still found by its id.
_MONITORS_SQL = """
    SELECT m.action_id::text, a.name FROM auto_monitors m
    LEFT JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id AND a.trigger_config->>'monitor' = 'true'
    WHERE m.org_id = %s AND m.kind IN ('monitor', 'gone') AND m.action_id IS NOT NULL
"""
_INCIDENTS_SQL = """
    SELECT DISTINCT r.incident_id::text FROM action_runs r
    WHERE r.org_id = %s AND r.action_id::text = ANY(%s) AND r.incident_id IS NOT NULL
      AND r.trigger_context->>'opened_incident' = 'true'
      AND NOT EXISTS (SELECT 1 FROM incident_alerts a WHERE a.incident_id = r.incident_id AND a.source_type <> 'monitor')
"""
# A monitor's runs, the runs that wrote or fixed its checks, its incidents' investigations,
# and the runs that made the monitors.
_CHATS_SQL = """
    SELECT s.id FROM chat_sessions s WHERE s.org_id = %(org)s AND (
        s.id IN (SELECT r.chat_session_id FROM action_runs r
                 WHERE r.org_id = %(org)s AND r.action_id::text = ANY(%(monitors)s))
        OR s.ui_state->'triggerMetadata'->>'action_id' = ANY(%(monitors)s)
        OR s.incident_id::text = ANY(%(incidents)s)
        OR s.id IN (SELECT m.session_id FROM auto_monitors m WHERE m.org_id = %(org)s AND m.kind = 'run'))
"""
_STUDIES_SQL = """
    SELECT a.id::text FROM artifacts a WHERE a.org_id = %s AND a.category = 'artifact'
      AND split_part(a.title, ' ', 3) = ANY(%s) AND a.title LIKE 'Monitor study: %%'
"""


def _say(line: str) -> None:
    sys.stdout.write(line + "\n")


def _orgs(cur) -> List[tuple]:
    """(org id, one of its users): users is not row-secured, and each org's rows need its context."""
    cur.execute("SELECT DISTINCT ON (org_id) org_id, id FROM users WHERE org_id IS NOT NULL ORDER BY org_id, id")
    return cur.fetchall()


def find(cur, conn) -> List[Dict[str, Any]]:
    """What a reset would delete, one entry per organization that has any of it."""
    from utils.auth.stateless_auth import set_rls_context

    found = []
    for org_id, user_id in _orgs(cur):
        if set_rls_context(cur, conn, user_id, log_prefix="[AutoMonitorsReset]") != org_id:
            continue
        cur.execute(_MONITORS_SQL, (org_id,))
        made = cur.fetchall()
        monitors, names = [r[0] for r in made], sorted(r[1] for r in made if r[1])
        cur.execute("SELECT name FROM organizations WHERE id = %s", (org_id,))
        org_name = (cur.fetchone() or [""])[0] or ""
        cur.execute(_INCIDENTS_SQL, (org_id, monitors))
        incidents = [r[0] for r in cur.fetchall()]
        cur.execute(_CHATS_SQL, {"org": org_id, "monitors": monitors, "incidents": incidents})
        chats = [r[0] for r in cur.fetchall()]
        cur.execute(_STUDIES_SQL, (org_id, monitors))
        studies = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT COUNT(*) FROM auto_monitors WHERE org_id = %s", (org_id,))
        rows = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM user_preferences WHERE org_id = %s AND preference_key = %s",
                    (org_id, auto_monitors.PREFERENCE))
        setting = cur.fetchone()[0]
        if monitors or chats or rows or setting:
            found.append({"org_id": org_id, "name": org_name, "names": names, "user_id": user_id, "monitors": monitors, "incidents": incidents,
                          "chats": chats, "studies": studies, "rows": rows, "setting": setting})
    return found


def delete(cur, conn, org: Dict[str, Any]) -> None:
    """Delete one organization's, in the order the module's docstring gives. One transaction."""
    from utils.auth.stateless_auth import set_rls_context

    org_id = org["org_id"]
    if set_rls_context(cur, conn, org["user_id"], log_prefix="[AutoMonitorsReset]") != org_id:
        raise RuntimeError("no context for org %s" % org_id)
    # An alert attached since the list was shown makes the incident one to keep: its chats are in that list.
    cur.execute(_INCIDENTS_SQL, (org_id, org["monitors"]))
    if {r[0] for r in cur.fetchall()} != set(org["incidents"]):
        conn.rollback()
        raise RuntimeError("the incidents of org %s changed since they were listed: run this again" % org_id)
    cur.execute("DELETE FROM incidents WHERE org_id = %s AND id::text = ANY(%s)", (org_id, org["incidents"]))
    cur.execute("DELETE FROM chat_sessions WHERE org_id = %s AND id = ANY(%s)", (org_id, org["chats"]))
    cur.execute("DELETE FROM artifacts WHERE org_id = %s AND id::text = ANY(%s)", (org_id, org["studies"]))
    cur.execute("DELETE FROM actions WHERE org_id = %s AND id::text = ANY(%s) AND trigger_config->>'monitor' = 'true'",
                (org_id, org["monitors"]))
    cur.execute("DELETE FROM user_preferences WHERE org_id = %s AND preference_key = %s",
                (org_id, auto_monitors.PREFERENCE))
    cur.execute("DELETE FROM auto_monitors WHERE org_id = %s", (org_id,))
    conn.commit()


def main() -> int:
    from utils.db.connection_pool import db_pool

    if auto_monitors.enabled():
        _say("AUTO_MONITORS_ENABLED is on. Turn it off and restart first, so nothing new is made meanwhile.")
        return 1
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        found = find(cur, conn)
        if not found:
            _say("Nothing to delete: automatic monitors made nothing here.")
            return 0
        _say("This deletes, in %d organization(s):" % len(found))
        for org in found:
            _say("  %s (%s): %d monitors, %d incidents they opened, %d chats, %d studies, %d rows of auto_monitors%s" % (
                org["name"] or "no name", org["org_id"], len(org["names"]), len(org["incidents"]), len(org["chats"]),
                len(org["studies"]), org["rows"], ", the Slack setting" if org["setting"] else ""))
            if org["names"]:
                _say("    monitors: %s" % ", ".join(org["names"]))
        _say("Monitors people made are not touched. Slack messages, audit logs and usage records stay.")
        if input("Type yes to delete: ").strip().lower() != "yes":
            _say("Nothing deleted.")
            return 1
        for org in found:
            delete(cur, conn, org)
            _say("  %s: done" % (org["name"] or org["org_id"]))
        _say("Deleted. Slack posts stay; a button on one now answers that the monitor no longer exists.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
