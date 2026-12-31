"""manage_alert: Aurora makes, changes, mutes and stops alerts, its own and connected ones.

One of its own is a scheduled Action marked as a monitor, whose instructions are one plain
sentence. The study, the checks, the incident and its closing all follow from that row
(services/actions/monitor_*.py), so this tool only writes the row the Monitoring page writes.
"""
import json
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from pydantic import BaseModel, Field

from chat.backend.agent.tools.introspection_tools import IntrospectionError, _cursor, introspection_tool
from services.actions.alert_scan_action import MAX_NEW_PER_RUN, SYSTEM_KEY as SCAN_KEY, is_on
from services.actions.monitor_verdict import MAX_MUTE_HOURS, MONITOR_MODE, MUTED_BY, MUTED_UNTIL, is_muted, muted_until
from services.alert_sources import change
from services.detection import deletions
from utils.auth import waiting_yes
from utils.query_helpers import fetch_dicts
from utils.validation import is_valid_uuid

# A monitor's own run is once a day; its checks run every 15 minutes with no model (monitor_checks.py).
INTERVAL_SECONDS = 86400
# Aurora quiets an alert by itself after this many firings in this many days with nobody acting.
QUIET_AFTER, QUIET_DAYS = 5, 14
_MARKED = "trigger_config->>'monitor' = 'true'"

DESCRIPTION = (
    "Alerts: Aurora's own (monitors), and connected ones in Datadog and PagerDuty. op='scan': work out what nothing "
    "watches and make the alerts. Use it when someone asks Aurora to watch for things breaking without naming one thing "
    "(which alerts to text them is their own note, not this); "
    "never ask them what to watch. op='create': watch one thing they named. op='list': Aurora's own, and which are "
    "muted (query_datadog lists Datadog's). op='change': a new sentence, or for Datadog a new threshold; when someone "
    "says an alert was noise, change its sentence so that it leaves that out. When the Datadog monitor is defined in a "
    "connected repo, open a pull request there instead. op='mute' always has an end. op='ack' and 'close': PagerDuty. "
    "op='delete': stop watching it, Aurora's own only. A Datadog alert can be muted, unmuted or given a new threshold, a "
    "PagerDuty incident acknowledged, muted or closed; anything else is done there, so do not offer it. "
    "op='quiet' is for the alert scan only."
)
_ONLY_MAKES = ("from here alerts can be made, and nothing else. Changing, muting or deleting one is done in Aurora's web chat or "
               "by text")


def _then(act: str) -> Optional[str]:
    """What is true once it is done, for the model to pass on rather than guess."""
    if act == "delete":
        return "None of its checks run any more."
    if act not in ("create", "change"):
        return None
    from services.actions import monitor_checks

    between = (" In between, quick checks run every 15 minutes, and one that goes off starts a full look early."
               if monitor_checks.enabled() else "")
    return ("%s starts within a few minutes: Aurora learns what healthy looks like. After that it takes a full look once "
            "a day.%s A problem opens an incident." % (
                "Its first look" if act == "create" else "Its old checks have stopped. A new first look", between))


class ManageAlertArgs(BaseModel):
    op: Literal["scan", "list", "create", "change", "mute", "unmute", "ack", "close", "delete", "quiet"]
    source: Literal["aurora", "datadog", "pagerduty"] = "aurora"
    alert_id: str = Field(default="", description=(
        "Aurora's monitor id from op='list', the Datadog monitor id, or the PagerDuty incident id."))
    account: str = Field(default="", description="Datadog: the org's label, when several are connected.")
    asset: str = Field(default="", description="create: the bare service name, as incidents name it.")
    watch: str = Field(default="", description="create, change: one plain sentence saying what must keep working.")
    threshold: Optional[float] = Field(default=None, description="change, for Datadog: the new critical threshold.")
    until: str = Field(default="", description="mute: when it ends, ISO 8601 UTC, at most 7 days ahead.")
    reason: str = Field(default="", description="quiet: what the firings' reports showed.")


def _run_kind(cur, org_id: str) -> str:
    """'person', 'scan' (Aurora's own scan) or 'aurora' (any other run nobody asked for)."""
    from chat.backend.agent.tools.cloud_tools import get_state_context
    from utils.run_identity import started_by_aurora

    state = get_state_context()
    meta = getattr(state, "trigger_metadata", None) or {}
    if meta.get("source") == "action":
        cur.execute("SELECT system_key FROM actions WHERE id = %s AND org_id = %s", (meta.get("action_id"), org_id))
        row = cur.fetchone()
        return "scan" if row and row[0] == SCAN_KEY else "aurora"
    # A background run that does not say who asked, or that maps the infrastructure, was not asked for an alert.
    if getattr(state, "is_background", False) and meta.get("source") in (None, "", "prediscovery"):
        return "aurora"
    return "aurora" if started_by_aurora(meta) else "person"


def _allow(cur, user_id: str, org_id: str, kind: str, op: str, source: str) -> None:
    from chat.backend.agent.access.mode_access_controller import ModeAccessController
    from chat.backend.agent.tools.cloud_tools import get_state_context
    from utils.auth import command_gate
    from utils.auth.connector_access import may_use, pinned_roles
    from utils.auth.enforcer import enforce_with_reload

    state = get_state_context()
    # A Slack guest, and anyone in Teams, runs under the connector owner's id, so the role check alone would pass.
    borrowed = pinned_roles() is not None or (getattr(state, "trigger_metadata", None) or {}).get("source") == "teams"
    if borrowed or not enforce_with_reload(user_id, org_id, "actions", "write"):
        raise IntrospectionError("Changing alerts needs the editor role, in the app or in Slack.")
    if kind == "aurora" or (kind == "scan") != (op == "quiet") and not (kind == "scan" and op == "create"):
        raise IntrospectionError("Only %s can do this." % ("the alert scan" if op == "quiet" else "a person"))
    if source != "aurora" and not may_use(user_id, source):
        raise IntrospectionError("You have no access to %s here." % source)
    if op not in ("list", "create", "scan") and kind == "person" and ModeAccessController.is_read_only_mode(getattr(state, "mode", None)):
        if getattr(state, "is_background", False):
            raise IntrospectionError("Not done: %s." % _ONLY_MAKES)
        raise IntrospectionError("Ask mode makes alerts and changes nothing else. Switch to Agent mode.")
    if op != "list" and command_gate._told_by_token("ask"):
        raise IntrospectionError("This chat was asked to read only. A change needs mode \"agent\".")
    if "scan" in (op, kind) and not is_on(cur, org_id):
        raise IntrospectionError("Aurora setting up alerts by itself is off for this organization. An admin turns on "
                                 "Alert Scan under Activity, Features. Until then, make alerts for the services they name.")


def _confirm(user_id: str, summary: str) -> None:
    from utils.auth.command_gate import gate_action

    # Never pre-approved: text in an alert must not be able to silence one.
    gate = gate_action(user_id=user_id, tool_name="manage_alert", summary=summary, allow_org_preapproval=False)
    if not gate.allowed:
        raise IntrospectionError("Not done: %s. Proposed: %s" % (
            _ONLY_MAKES if gate.code == "BACKGROUND_DENIED" else gate.block_reason, summary))


def _monitor_on(cur, org_id: str, asset: str) -> Optional[dict]:
    from services.actions.monitor_checks import load_action

    cur.execute("SELECT id FROM actions WHERE org_id = %s AND lower(name) = lower(%s) AND " + _MARKED, (org_id, asset))
    row = cur.fetchone()
    return load_action(cur, org_id, row[0]) if row else None


def _create(cur, org_id: str, user_id: str, kind: str, asset: str, watch: str) -> dict:
    asset, watch = " ".join(asset.split())[:255], " ".join(watch.split())[:500]
    if not asset or not watch:
        raise IntrospectionError("This needs asset and watch.")
    # One at a time per org, so two runs cannot both make the same monitor.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("make-monitor:" + org_id,))
    found = _monitor_on(cur, org_id, asset)
    if found:
        return {"status": "exists", "alert_id": found["id"], "on": found["enabled"], "muted": is_muted(found["trigger_config"])}
    if kind == "scan":
        cur.execute("SELECT COUNT(*) FROM actions WHERE org_id = %s AND description = %s "
                    "AND created_at > NOW() - INTERVAL '1 hour' AND " + _MARKED, (org_id, SCAN_KEY))
        if cur.fetchone()[0] >= MAX_NEW_PER_RUN:
            raise IntrospectionError("This scan has made its %d monitors. List the rest in memory." % MAX_NEW_PER_RUN)
    if waiting_yes.on():  # by text every change waits for a YES
        _confirm(user_id, "Make an alert on '%s': %s" % (asset, watch))
    cur.execute(
        "INSERT INTO actions (org_id, created_by, name, description, instructions, trigger_type, trigger_config, mode) "
        "VALUES (%s, %s, %s, %s, %s, 'on_schedule', %s, %s) RETURNING id",
        (org_id, user_id, asset, SCAN_KEY if kind == "scan" else None, watch,
         json.dumps({"interval_seconds": INTERVAL_SECONDS, "monitor": True}), MONITOR_MODE),
    )
    return {"status": "created", "alert_id": str(cur.fetchone()[0]), "then": _then("create")}


# One row per incident the alert opened or joined: how serious, on what, and whether a person did anything in it.
# Only since Aurora last quieted it, and since the scan was turned on: before that no firing is marked serious.
_FIRINGS_SQL = """
    SELECT CASE WHEN i.person_alert->>'level' IN ('DOWN', 'SERIOUS') THEN 'told' ELSE i.severity END, i.alert_service,
           EXISTS (SELECT 1 FROM audit_log l WHERE l.org_id = i.org_id AND l.user_id <> 'aurora' AND (
                       l.resource_type IN ('incident', 'postmortem') AND l.resource_id = i.id::text
                       OR l.resource_type = 'suggestion' AND l.resource_id IN (
                           SELECT g.id::text FROM incident_suggestions g WHERE g.incident_id = i.id)))
           -- A chat of theirs on it, or a message of theirs after an answer in the investigation's own.
           OR EXISTS (SELECT 1 FROM chat_sessions s WHERE s.incident_id = i.id AND s.org_id = i.org_id AND (
                      s.started_by_aurora IS NOT TRUE
                      OR jsonb_path_query_array(s.messages, '$[*].sender')::text LIKE '%%"bot"%%"user"%%'))
           -- Whoever Aurora told about it answered (utils/notifications/person_alerts.py).
           OR COALESCE(jsonb_path_exists(i.person_alert, '$.people.*.answered'), FALSE)
           OR jsonb_array_length(COALESCE(i.person_alert->'not_theirs', '[]')) > 0
    FROM incidents i WHERE i.org_id = %(org)s AND i.started_at > NOW() - %(days)s * INTERVAL '1 day'
      AND i.started_at > (SELECT a.updated_at FROM actions a WHERE a.org_id = %(org)s AND a.system_key = %(scan)s)
      AND NOT EXISTS (SELECT 1 FROM audit_log q WHERE q.org_id = %(org)s AND q.action = 'alert_quiet'
                      AND q.resource_type = %(source)s AND q.resource_id = %(id)s AND q.created_at >= i.started_at)
      AND """
_BY = {
    "aurora": """EXISTS (SELECT 1 FROM action_runs r WHERE r.incident_id = i.id AND r.action_id::text = %(id)s
                         AND r.trigger_context->>'opened_incident' = 'true')""",
    "datadog": """EXISTS (SELECT 1 FROM incident_alerts a WHERE a.incident_id = i.id AND a.source_type = 'datadog'
                          AND a.alert_title !~* '^\\[Recovered'
                          AND regexp_replace(a.alert_title, '^\\[[^]]*\\]\\s*', '') = %(name)s)""",
}


def _may_quiet(cur, org_id: str, user_id: str, source: str, alert_id: str, name: str = "") -> str:
    """The service a Datadog alert is on. Raises unless it kept firing, nobody acted, and a serious problem
    would still reach someone."""
    cur.execute(_FIRINGS_SQL + _BY[source], {"org": org_id, "days": QUIET_DAYS, "scan": SCAN_KEY,
                                             "source": source, "id": alert_id, "name": name})
    firings = cur.fetchall()
    acted = sum(bool(row[2]) for row in firings)
    if len(firings) < QUIET_AFTER or acted:
        raise IntrospectionError("Left alone: it fired %d times in %d days, and someone acted on %d."
                                 % (len(firings), QUIET_DAYS, acted))
    if any(row[0] == "told" for row in firings):
        raise IntrospectionError("Left alone: someone was told that one of its firings was serious.")
    if source == "aurora":
        if any(row[0] == "critical" for row in firings):
            raise IntrospectionError("Left alone: one of its firings was serious.")
        return ""
    # Datadog's mute lets nothing through, so a monitor of Aurora's own must already know and watch the service.
    from services.actions.monitor_study import saved_study

    services = {row[1] for row in firings}
    asset = services.pop() if len(services) == 1 and "unknown" not in services else ""
    ours = _monitor_on(cur, org_id, asset)
    if not ours or not ours["enabled"] or is_muted(ours["trigger_config"]) or not saved_study(user_id, ours):
        raise IntrospectionError("Left alone: Aurora has no working alert of its own on %s yet. Make one now, and the "
                                 "next scan can quiet this." % asset if asset else "Left alone: it names no one service.")
    return asset


def _mute_end(until: str) -> datetime:
    now, end = datetime.now(timezone.utc), muted_until({MUTED_UNTIL: until})
    if not end or not now < end <= now + timedelta(hours=MAX_MUTE_HOURS):
        raise IntrospectionError("A mute needs an end, at most 7 days from now. It is now %s." % now.strftime("%A %Y-%m-%dT%H:%MZ"))
    return end


def _where_they_are(end: datetime, user_id: str) -> str:
    """When a mute ends, on the person's own clock."""
    from zoneinfo import ZoneInfo

    with _cursor(user_id) as (cur, _org_id):
        cur.execute("SELECT timezone FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
    try:
        end = end.astimezone(ZoneInfo(row[0]))
    except (KeyError, OSError, TypeError, ValueError):
        pass  # none saved, or not one: UTC
    return end.strftime("%a %b %d, %H:%M ") + (end.tzname() or "UTC")


@introspection_tool
def manage_alert(op: str, source: str = "aurora", alert_id: str = "", account: str = "", asset: str = "",
                 watch: str = "", threshold: Optional[float] = None, until: str = "", reason: str = "",
                 *, user_id: str, **_) -> dict:
    from routes.audit_routes import record_audit_event
    from services.actions import monitor_checks
    from services.actions.coverage_scan_action import start_after_prediscovery

    monitor = None
    with _cursor(user_id) as (cur, org_id):
        if op == "list":
            cur.execute("SELECT id, name, instructions, enabled, trigger_config FROM actions "
                        "WHERE org_id = %s AND " + _MARKED + " ORDER BY name", (org_id,))
            return {"alerts": [{"alert_id": str(m["id"]), "asset": m["name"], "watch": m["instructions"], "on": m["enabled"],
                                "muted_until": m["trigger_config"][MUTED_UNTIL] if is_muted(m["trigger_config"]) else None}
                               for m in fetch_dicts(cur)]}
        kind = _run_kind(cur, org_id)
        _allow(cur, user_id, org_id, kind, op, source)
        if op == "create" and source != "aurora":
            raise IntrospectionError("Aurora makes its own alerts only, not one in %s." % source)
        if op == "create":
            done = _create(cur, org_id, user_id, kind, asset, watch)
            cur.connection.commit()
        elif source == "aurora" and op != "scan":
            monitor = monitor_checks.load_action(cur, org_id, alert_id) if is_valid_uuid(alert_id) else None
            if not monitor or not (monitor["trigger_config"] or {}).get("monitor") or op in ("ack", "close"):
                raise IntrospectionError("Aurora has no such alert, or cannot do that to it. Use op='list'.")
    if op == "create":
        if done["status"] == "created":
            record_audit_event(org_id, user_id, "alert_create", "aurora", done["alert_id"], {"watch": watch})
        return done
    if op == "scan":
        if waiting_yes.on():
            _confirm(user_id, "Start the Alert Scan: it makes alerts for what nothing watches, and mutes the ones nobody acts on")
        return {"status": "started" if start_after_prediscovery(user_id, "manual") else "already running"}

    act = "mute" if op == "quiet" else op
    end = datetime.now(timezone.utc) + timedelta(hours=MAX_MUTE_HOURS) if op == "quiet" else _mute_end(until) if op == "mute" else None
    watch, to = " ".join(watch.split())[:500], ""
    try:
        if monitor:
            # Quoted: by text a delete waits for this exact name, so an apostrophe in it must not end it.
            name, to = "the Aurora alert '%s'" % " ".join(monitor["name"].replace("'", "\u2019").split()), watch
            if op == "change" and not watch:
                raise IntrospectionError("change needs watch.")
        else:
            # Read first, so a change that cannot be made is refused before anyone is asked, and they see what it is.
            theirs = change.Datadog(user_id, alert_id, act, account) if source == "datadog" else change.PagerDuty(user_id, alert_id, act)
            name = "%s (id %s%s)" % (" ".join(theirs.name.split()), alert_id, ", %s" % account if account else "")
            to = theirs.set_threshold(threshold) if op == "change" else ""
        if op == "quiet":
            if is_muted(monitor["trigger_config"]) if monitor else source != "datadog" or theirs.monitor.get("priority") in (1, 2):
                raise IntrospectionError("Left alone: it is muted already, or only a person may mute it.")
            with _cursor(user_id) as (cur, org_id):
                service = _may_quiet(cur, org_id, user_id, source, alert_id, "" if monitor else theirs.monitor.get("name") or "")
            if service:
                theirs.only(service)
        summary = {"mute": "Mute %s until %s" % (name, _where_they_are(end, user_id) if end else ""),
                   "change": "Change %s to: %s" % (name, to), "ack": "Acknowledge %s" % name}.get(
                       act, "%s %s" % (act.capitalize(), name))
        if op != "quiet":
            _confirm(user_id, summary)
        if not monitor:
            theirs.apply(end)
    except change.Refused as exc:
        raise IntrospectionError(str(exc))

    if monitor:
        if act == "delete":
            sql, values = "DELETE FROM actions", ()
        elif act == "change":
            # A mute that ends now has it look again at once (scheduler._mute_ended), not a day later with no checks till then.
            again = {} if is_muted(monitor["trigger_config"]) else {MUTED_UNTIL: datetime.now(timezone.utc).isoformat()}
            sql = "UPDATE actions SET instructions = %s, trigger_config = trigger_config || %s::jsonb, updated_at = NOW()"
            values = (watch, json.dumps(again))
        else:
            sql = "UPDATE actions SET trigger_config = trigger_config || %s::jsonb, updated_at = NOW()"
            values = (json.dumps({MUTED_UNTIL: (end or datetime.now(timezone.utc)).isoformat(),
                                  MUTED_BY: "aurora" if op == "quiet" else "person"}),)
        with _cursor(user_id) as (cur, org_id):
            cur.execute(sql + " WHERE id = %s AND org_id = %s AND instructions = %s",
                        values + (alert_id, org_id, monitor["instructions"]))
            gone = not cur.rowcount
            cur.connection.commit()
        if gone:
            raise IntrospectionError("Nothing was changed: someone changed or deleted that alert meanwhile.")
        if act == "delete":
            deletions.note_monitor(user_id, monitor)
    record_audit_event(org_id, user_id, "alert_" + op, source, alert_id, {
        "summary": summary, "reason": reason[:300],
        "before": monitor and {"watch": monitor["instructions"], "config": monitor["trigger_config"]}})
    then = _then(act) if monitor else None
    if then and act == "change" and is_muted(monitor["trigger_config"]):
        then = "It stays muted. The new sentence is studied when the mute ends."
    return {"status": "done", "summary": summary, **({"then": then} if then else {})}
