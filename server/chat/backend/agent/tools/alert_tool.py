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
from services.actions.monitor_verdict import MAX_MUTE_HOURS, MONITOR_MODE, MUTED_UNTIL, is_muted, muted_until
from services.alert_sources import change
from utils.auth import waiting_yes
from utils.query_helpers import fetch_dicts
from utils.validation import is_valid_uuid

# A monitor's own run is once a day; its checks run every 15 minutes with no model (monitor_checks.py).
INTERVAL_SECONDS = 86400
_MARKED = "trigger_config->>'monitor' = 'true'"

DESCRIPTION = (
    "Alerts: Aurora's own (monitors), and connected ones in Datadog and PagerDuty. op='create': watch one thing they "
    "named; when they named none, ask which (which alerts to text them is their own note, not this). op='list': Aurora's own, and which are "
    "muted (query_datadog lists Datadog's). op='change': a new sentence, or for Datadog a new threshold; when someone "
    "says an alert was noise, change its sentence so that it leaves that out. When the Datadog monitor is defined in a "
    "connected repo, open a pull request there instead. op='mute' always has an end. op='ack' and 'close': PagerDuty. "
    "op='delete': stop watching it, Aurora's own only. A Datadog alert can be muted, unmuted or given a new threshold, a "
    "PagerDuty incident acknowledged, muted or closed; anything else is done there, so do not offer it."
)
SCAN = (
    " op='scan': work out what nothing watches and set up a monitor for each. Use it when someone asks Aurora to watch "
    "for things breaking without naming one thing (\"tell me when my services go down\"): call it straight away, with no "
    "list or look around first, and never ask them what to watch. Afterwards say what its answer says and "
    "no more: nothing about what exists or what it will find, which is not known yet."
)
_ONLY_MAKES = ("from here alerts can be made, and nothing else. Changing, muting or deleting one is done in Aurora's web chat or "
               "by text")


def _with_parts(count: int) -> str:
    """What a delete of a system takes with it."""
    if not count:
        return ""
    if count == 1:
        return " and the monitor of its one part"
    return " and the %d monitors of its parts" % count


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
    op: Literal["list", "create", "scan", "change", "mute", "unmute", "ack", "close", "delete"]
    source: Literal["aurora", "datadog", "pagerduty"] = "aurora"
    alert_id: str = Field(default="", description=(
        "Aurora's monitor id from op='list', the Datadog monitor id, or the PagerDuty incident id."))
    account: str = Field(default="", description="Datadog: the org's label, when several are connected.")
    asset: str = Field(default="", description="create: the bare service name, as incidents name it.")
    watch: str = Field(default="", description="create, change: one plain sentence saying what must keep working.")
    threshold: Optional[float] = Field(default=None, description="change, for Datadog: the new critical threshold.")
    until: str = Field(default="", description="mute: when it ends, ISO 8601 UTC, at most 7 days ahead.")
    why: str = Field(default="", description="create, in the run after discovery only: why it is needed, one plain sentence.")


def description() -> str:
    """What the model is told. With automatic monitors on, a request that names nothing starts the scan."""
    from services.actions import auto_monitors

    if not auto_monitors.enabled():
        return DESCRIPTION
    return DESCRIPTION.replace("; when they named none, ask which", "; when they named none, call op='scan' and make "
                               "none yourself").replace(" op='list':", SCAN + " op='list':", 1)


class ReportServicesArgs(BaseModel):
    idle: list[dict] = Field(default_factory=list, description="Systems skipped as idle: [{service, why}].")
    gone: list[str] = Field(default_factory=list, description="Assets of by_discovery monitors whose service no longer exists.")
    unreadable: list[str] = Field(default_factory=list, description="Accounts that could not be read in this run.")
    seen: list[str] = Field(default_factory=list, description="Assets of by_discovery monitors whose service was seen running.")
    found: int = Field(default=0, description="How many systems you found in all, the idle ones included.")
    covered: int = Field(default=0, description="How many of those already had an alert that can fire.")
    read: list[str] = Field(default_factory=list, description="Each account or cluster you did read in this run, by its id.")


def _a_person_asked(state) -> bool:
    from utils.run_identity import started_by_aurora

    meta = getattr(state, "trigger_metadata", None) or {}
    # A background run that does not say who asked, or that maps the infrastructure, was not asked for an alert.
    unasked = getattr(state, "is_background", False) and meta.get("source") in (None, "", "prediscovery")
    return not (unasked or meta.get("source") == "action" or started_by_aurora(meta))


def _borrowed(state) -> bool:
    """A Slack guest, and anyone in Teams, runs under the connector owner's id: the owner's role is not theirs."""
    from utils.auth.connector_access import pinned_roles

    return pinned_roles() is not None or (getattr(state, "trigger_metadata", None) or {}).get("source") == "teams"


_NO_LATE_ANSWER = ("slack_button", "google_chat", "google_chat_button")
_NEEDS_EDITOR = "Changing alerts needs the editor role, in the app or in Slack."


def _allow_its_run(user_id: str, org_id: str, op: str) -> None:
    """The run after discovery makes monitors and does nothing else to one, under the admin it runs as."""
    from services.actions import auto_monitors
    from utils.auth.enforcer import enforce_with_reload

    if op != "create" or not auto_monitors.enabled():
        raise IntrospectionError("Discovery only makes alerts. It never changes, mutes or deletes one.")
    if not enforce_with_reload(user_id, org_id, "actions", "write"):
        raise IntrospectionError(_NEEDS_EDITOR)


def _allow(user_id: str, org_id: str, op: str, source: str) -> None:
    from chat.backend.agent.access.mode_access_controller import ModeAccessController
    from chat.backend.agent.tools.cloud_tools import get_state_context
    from services.actions import auto_monitors
    from utils.auth import command_gate
    from utils.auth.connector_access import may_use
    from utils.auth.enforcer import enforce_with_reload

    state = get_state_context()
    if auto_monitors.is_its_run(state):
        _allow_its_run(user_id, org_id, op)
        return
    # Under a borrowed id the role check alone would pass.
    if _borrowed(state) or not enforce_with_reload(user_id, org_id, "actions", "write"):
        raise IntrospectionError(_NEEDS_EDITOR)
    if not _a_person_asked(state):
        raise IntrospectionError("Only a person can do this.")
    if source != "aurora" and not may_use(user_id, source):
        raise IntrospectionError("You have no access to %s here." % source)
    if op not in ("create", "scan") and ModeAccessController.is_read_only_mode(getattr(state, "mode", None)):
        if getattr(state, "is_background", False):
            raise IntrospectionError("Not done: %s." % _ONLY_MAKES)
        raise IntrospectionError("Ask mode makes alerts and changes nothing else. Switch to Agent mode.")
    if command_gate._told_by_token("ask"):
        raise IntrospectionError("This chat was asked to read only. A change needs mode \"agent\".")


def _confirm(user_id: str, summary: str) -> None:
    from utils.auth.command_gate import gate_action

    # Never pre-approved: text in an alert must not be able to silence one.
    gate = gate_action(user_id=user_id, tool_name="manage_alert", summary=summary, allow_org_preapproval=False)
    if not gate.allowed:
        raise IntrospectionError("Not done: %s. Proposed: %s" % (
            _ONLY_MAKES if gate.code == "BACKGROUND_DENIED" else gate.block_reason, summary))


def _said(account: str) -> str:
    return " ".join(account.split())[:80]


def _stopped(org_id: str, state) -> Optional[dict]:
    """Why the run that makes monitors must make and report nothing more, as its answer, or None. Things change
    while it goes: another run took the organization, or the person it is for left (run_auto_monitors writes
    the hold and that person into the run's metadata)."""
    from services.actions import auto_monitors

    meta = getattr(state, "trigger_metadata", None) or {}
    if auto_monitors.taken_over(org_id, str(meta.get("hold") or "")):
        return dict(auto_monitors.TAKEN_OVER)
    if auto_monitors.asker_lost(org_id, str(meta.get("asked_by") or ""), meta.get("trigger") == auto_monitors.ASKED):
        return dict(auto_monitors.ASKER_LOST)
    return None


def _monitor_on(cur, org_id: str, asset: str) -> Optional[dict]:
    from services.actions.monitor_checks import load_action

    cur.execute("SELECT id FROM actions WHERE org_id = %s AND lower(name) = lower(%s) AND " + _MARKED, (org_id, asset))
    row = cur.fetchone()
    return load_action(cur, org_id, row[0]) if row else None


def _create(cur, org_id: str, user_id: str, asset: str, watch: str, account: str = "", why: str = "",
            session_id: str = "") -> dict:
    """*session_id*: the run that makes monitors after discovery, when this is one. Its monitors are kept in auto_monitors."""
    from services.actions import auto_monitors

    asset, watch = " ".join(asset.split())[:255], " ".join(watch.split())[:500]
    if not asset or not watch:
        raise IntrospectionError("This needs asset and watch.")
    # One at a time per org, so two runs cannot both make the same monitor.
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("make-monitor:" + org_id,))
    found = _monitor_on(cur, org_id, asset)
    other = auto_monitors.elsewhere(cur, org_id, found["id"], account) if found and session_id else None
    if other:
        # Not "exists": the run would take the second system for watched, and nobody would hear of it.
        return {"status": "name taken", "why": (
            "The monitor named '%s' watches the one in %s. If the one in %s is another system, make its monitor with "
            "the account in the asset, such as '%s (%s)'." % (asset, other, _said(account), asset, _said(account)))}
    if found:
        return {"status": "exists", "alert_id": found["id"], "on": found["enabled"], "muted": is_muted(found["trigger_config"])}
    if session_id and not (why.strip() and account.strip()):
        # Without the account a later run could not tell a service that is gone from one Aurora lost access to.
        raise IntrospectionError("This needs account (where it runs, by its id) and why (one plain sentence on why "
                                 "the monitor is needed).")
    if session_id:
        refused = auto_monitors.refusal(cur, org_id, session_id, asset, account)
        if refused:
            return {"status": "skipped", "why": refused}
    if waiting_yes.on():  # by text every change waits for a YES
        _confirm(user_id, "Make an alert on '%s': %s" % (asset, watch))
    cur.execute(
        "INSERT INTO actions (org_id, created_by, name, instructions, trigger_type, trigger_config, mode) "
        "VALUES (%s, %s, %s, %s, 'on_schedule', %s, %s) RETURNING id",
        (org_id, user_id, asset, watch, json.dumps({"interval_seconds": INTERVAL_SECONDS, "monitor": True}), MONITOR_MODE),
    )
    alert_id = str(cur.fetchone()[0])
    if session_id:
        auto_monitors.record(cur, org_id, session_id, asset, account, why, alert_id)
    return {"status": "created", "alert_id": alert_id, "then": _then("create")}


def _say_who_made(alerts: list, its: dict) -> None:
    """Mark the ones Aurora set up by itself, with why, and which system a part belongs to."""
    names = {alert["alert_id"]: alert["asset"] for alert in alerts}
    for alert in alerts:
        made = its.get(alert["alert_id"])
        if made:
            alert.update(by_discovery=True, why=made["why"])
            if names.get(made["system"]):
                alert["part_of"] = names[made["system"]]


def _for_its_run(alerts: list, its: dict) -> list:
    """The list for the run that makes monitors: it looks at systems, so the monitors of parts are names under theirs."""
    listed = {alert["alert_id"]: alert for alert in alerts}
    shown = []
    for alert in alerts:
        made = its.get(alert["alert_id"])
        system = listed.get(made["system"]) if made else None
        if system:
            system.setdefault("parts", []).append(alert["asset"])
            continue
        if made:
            alert.update(by_discovery=True, why=made["why"], account=made["account"])
        shown.append(alert)
    return shown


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
                 watch: str = "", threshold: Optional[float] = None, until: str = "", why: str = "",
                 *, user_id: str, **_) -> dict:
    from chat.backend.agent.tools.cloud_tools import get_state_context
    from routes.audit_routes import record_audit_event
    from services.actions import auto_monitors, monitor_checks
    from utils.auth.enforcer import enforce_with_reload

    monitor, parts = None, 0
    with _cursor(user_id) as (cur, org_id):
        if op == "list":
            cur.execute("SELECT id, name, instructions, enabled, trigger_config FROM actions "
                        "WHERE org_id = %s AND " + _MARKED + " ORDER BY name", (org_id,))
            alerts = [{"alert_id": str(m["id"]), "asset": m["name"], "watch": m["instructions"], "on": m["enabled"],
                       "muted_until": m["trigger_config"][MUTED_UNTIL] if is_muted(m["trigger_config"]) else None}
                      for m in fetch_dicts(cur)]
            state = get_state_context()
            in_run = auto_monitors.is_its_run(state)
            # Someone under a borrowed id hears what list always said, and no more. Nor does someone who may not
            # open the Monitoring page: why a monitor was made and how the latest run went name systems and accounts.
            if not (in_run or (auto_monitors.enabled() and not _borrowed(state)
                               and enforce_with_reload(user_id, org_id, "actions", "read"))):
                return {"alerts": alerts}
            # Which ones Aurora set up by itself and why. The run that does that also needs where, and what people deleted.
            its, deleted = auto_monitors.known(cur, org_id)
            if in_run:
                return {"alerts": _for_its_run(alerts, its), "deleted": deleted}
            _say_who_made(alerts, its)
            # A person's chat also hears how the latest run that sets monitors up ended, or that it is still going.
            run = auto_monitors.last_run(cur, org_id)
            return {"alerts": alerts, "last_run_by_aurora": run} if run else {"alerts": alerts}
        _allow(user_id, org_id, op, source)
        if op == "scan" and not auto_monitors.enabled():
            raise IntrospectionError("Aurora working out what to watch by itself is off on this install. Make alerts for "
                                     "the services they name.")
        if op == "create" and source != "aurora":
            raise IntrospectionError("Aurora makes its own alerts only, not one in %s." % source)
        if op == "create":
            state = get_state_context()
            run = str(getattr(state, "session_id", "") or "") if auto_monitors.is_its_run(state) else ""
            stopped = _stopped(org_id, state) if run else None
            if stopped:
                return stopped
            done = _create(cur, org_id, user_id, asset, watch, account, why, run)
            cur.connection.commit()
        elif source == "aurora" and op != "scan":
            monitor = monitor_checks.load_action(cur, org_id, alert_id) if is_valid_uuid(alert_id) else None
            if not monitor or not (monitor["trigger_config"] or {}).get("monitor") or op in ("ack", "close"):
                raise IntrospectionError("Aurora has no such alert, or cannot do that to it. Use op='list'.")
            parts = auto_monitors.parts_count(cur, org_id, alert_id) if op == "delete" else 0
    if op == "create":
        if done["status"] == "created":
            # *run*: Aurora set it up by itself, under the admin its monitors belong to.
            record_audit_event(org_id, user_id, "alert_create", "aurora", done["alert_id"],
                               {"watch": watch, "by": "auto_monitors", "why": " ".join(why.split())[:300]} if run
                               else {"watch": watch})
        return done
    if op == "scan":
        if waiting_yes.on():
            _confirm(user_id, "Find the systems nothing watches and set up a monitor for each, %d at most" % auto_monitors.MAX_NEW_PER_RUN)
        state = get_state_context()
        meta = getattr(state, "trigger_metadata", None) or {}
        reply = {"user_id": user_id, "org_id": org_id, "session_id": str(getattr(state, "session_id", "") or ""),
                 "source": meta.get("source") or "",
                 **{key: meta[key] for key in ("phone", "channel", "thread_ts") if meta.get(key)}}
        started = auto_monitors.start(user_id, asked=True, reply=reply)
        if started == auto_monitors.RUNNING:
            return {"status": "already running", "then": "A run is already queued or going, and this request adds nothing "
                                                         "to it. Its monitors show on the Monitoring page when it is "
                                                         "done. Ask later how it went."}
        if started == auto_monitors.TOO_MANY:
            return {"status": "not started", "why": "They started too many background runs in the last few minutes. "
                                                    "They can ask again in five minutes."}
        if started != auto_monitors.STARTED:
            return {"status": "not started", "why": "This organization has no admin who can own monitors. An admin "
                                                    "has to set that up first."}
        record_audit_event(org_id, user_id, "alert_scan", "aurora", "", {})
        return {"status": "started", "run": reply.get("run") or "", "then": (
            "Aurora is checking what nothing watches and sets up a monitor for each system, %d at most in one go, what "
            "customers use first. That takes a few minutes. It then studies each one, which takes longer, and adds a monitor for "
            "each of its parts. They show on the Monitoring page as they are made%s."
            % (auto_monitors.MAX_NEW_PER_RUN,
               # Only these are answered where they asked (auto_monitors._answer).
               "" if reply["source"] in _NO_LATE_ANSWER else ", and the result is added to this conversation when it is done"))}

    end = _mute_end(until) if op == "mute" else None
    watch, to = " ".join(watch.split())[:500], ""
    try:
        if monitor:
            # Quoted: by text a delete waits for this exact name, so an apostrophe in it must not end it.
            name, to = "the Aurora alert '%s'" % " ".join(monitor["name"].replace("'", "\u2019").split()), watch
            if op == "change" and not watch:
                raise IntrospectionError("change needs watch.")
        else:
            # Read first, so a change that cannot be made is refused before anyone is asked, and they see what it is.
            theirs = change.Datadog(user_id, alert_id, op, account) if source == "datadog" else change.PagerDuty(user_id, alert_id, op)
            name = "%s (id %s%s)" % (" ".join(theirs.name.split()), alert_id, ", %s" % account if account else "")
            to = theirs.set_threshold(threshold) if op == "change" else ""
        summary = {"mute": "Mute %s until %s" % (name, _where_they_are(end, user_id) if end else ""),
                   "change": "Change %s to: %s" % (name, to), "ack": "Acknowledge %s" % name}.get(
                       op, "%s %s%s" % (op.capitalize(), name, _with_parts(parts)))
        _confirm(user_id, summary)
        if not monitor:
            theirs.apply(end)
    except change.Refused as exc:
        raise IntrospectionError(str(exc))

    if monitor:
        if op == "delete":
            sql, values = "DELETE FROM actions", ()
        elif op == "change":
            # A mute that ends now has it look again at once (scheduler._mute_ended), not a day later with no checks till then.
            again = {} if is_muted(monitor["trigger_config"]) else {MUTED_UNTIL: datetime.now(timezone.utc).isoformat()}
            sql = "UPDATE actions SET instructions = %s, trigger_config = trigger_config || %s::jsonb, updated_at = NOW()"
            values = (watch, json.dumps(again))
        else:
            sql = "UPDATE actions SET trigger_config = trigger_config || %s::jsonb, updated_at = NOW()"
            values = (json.dumps({MUTED_UNTIL: (end or datetime.now(timezone.utc)).isoformat()}),)
        closed = []
        with _cursor(user_id) as (cur, org_id):
            if op == "delete":
                parts, closed = auto_monitors.deleted_by_hand(cur, org_id, alert_id, user_id)
            cur.execute(sql + " WHERE id = %s AND org_id = %s AND instructions = %s",
                        values + (alert_id, org_id, monitor["instructions"]))
            gone = not cur.rowcount
            if gone:
                # Nothing was deleted, so nothing is remembered as deleted.
                cur.connection.rollback()
            else:
                cur.connection.commit()
        if gone:
            raise IntrospectionError("Nothing was changed: someone changed or deleted that alert meanwhile.")
        auto_monitors.announce_closed(user_id, org_id, closed)
    record_audit_event(org_id, user_id, "alert_" + op, source, alert_id, {
        "summary": summary, "before": monitor and {"watch": monitor["instructions"], "config": monitor["trigger_config"]}})
    if parts:
        summary = "Delete %s%s" % (name, _with_parts(parts))  # a part may have been added or deleted since they were asked
    then = _then(op) if monitor else None
    if then and op == "change" and is_muted(monitor["trigger_config"]):
        then = "It stays muted. The new sentence is studied when the mute ends."
    return {"status": "done", "summary": summary, **({"then": then} if then else {})}


@introspection_tool
def report_services(idle: Optional[list] = None, gone: Optional[list] = None, unreadable: Optional[list] = None,
                    seen: Optional[list] = None, read: Optional[list] = None, found: int = 0, covered: int = 0, *, user_id: str, **_) -> dict:
    """The last call of the run that makes monitors after discovery (services/actions/auto_monitors.py)."""
    from chat.backend.agent.tools.cloud_tools import get_state_context
    from services.actions import auto_monitors

    state = get_state_context()
    if not auto_monitors.is_its_run(state) or not auto_monitors.enabled():
        raise IntrospectionError("Only the run that makes monitors after discovery reports this.")
    with _cursor(user_id) as (cur, org_id):
        stopped = _stopped(org_id, state)
        if stopped:
            return stopped
        done = auto_monitors.report(cur, org_id, str(getattr(state, "session_id", "") or ""), idle or [], gone or [],
                                    unreadable or [], tuple(seen or ()), read=tuple(read or ()),
                                    counts={"found": found, "covered": covered})
        cur.connection.commit()
    return done
