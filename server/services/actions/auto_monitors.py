"""Automatic monitors: after discovery, Aurora makes the monitors a company is missing.

Discovery maps what is running. A second run (``run_auto_monitors`` in
chat/background/prediscovery_task.py) then compares the map with the monitors and
alerts that exist, and makes a monitor for each system nothing watches, with
``manage_alert(op='create')``: the row the Monitoring page writes. That monitor's study
then makes a monitor of each part of the system (monitor_parts.py), whose row here
names the system's monitor (``parent_id``). The incidents follow as for any monitor.

``auto_monitors`` keeps what these runs made, for which service and why. A row
outlives its monitor, so one a person deleted is not made again. It also counts the
runs 20 hours or more apart that did not find the service any more (``missed``): at two, the
incidents channel is asked once whether to delete the monitor. A monitor deleted
that way is kept as kind ``gone``: if the service comes back, it is watched again.
A monitor a person made by hand has no row until a person deletes it: kind ``deleted``
then keeps its name, so that no run makes it again.

The run only makes monitors. It never changes, mutes or deletes one: the tool
refuses, and a delete happens only when a person presses Delete in Slack.

``AUTO_MONITORS_ENABLED`` is the switch for the whole install, on by default.
"""
import json
import logging
import os
import re
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple

from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[AutoMonitors]"
# Not "prediscovery": discovery finds its own last run, and its page its status, by that source.
SOURCE = "auto_monitors"
ASKED, AFTER_DISCOVERY = "asked", "discovery"
REPORT_TOOL = "report_services"
# Each new monitor starts with a study on the main model. Systems only: their parts come from that study.
MAX_NEW_PER_RUN = 10
# Covers the post about an account Aurora could not read and the question about a service that is gone. On by default.
PREFERENCE = "slack_auto_monitor_notifications"
ACTION_DELETE, ACTION_KEEP = "auto_monitor_delete", "auto_monitor_keep"
_MISSES_TO_ASK = 2
# Two misses are two daily discoveries only when they are this far apart: a run somebody
# starts by hand an hour after the nightly one is not a second day.
_HOURS_APART = 20
# A run that ended as it should: it reported, and its chat did not fail (the run row's answer).
_REPORTED, _ENDED_OK = "reported", "ok"
_TEXT_CHARS = 1500
# A running run's hold on its org: renewed every beat, gone this long after its worker died.
_HOLD_SECONDS, _HOLD_BEAT_SECONDS = 150, 30
_QUEUED_SECONDS = 600
# Celery's queue for what a person waits on (celery_config.py): workers take it before the default one.
_WAITED_ON_QUEUE = "high"
_IDLE_KEPT = 50
_WHY_CHARS = 300
_IDLE_WHY_CHARS = 90
_MONITOR, _IDLE, _UNREADABLE, _GONE, _RUN = "monitor", "idle", "unreadable", "gone", "run"
# A monitor a person made by hand and deleted: its name and no more, since nothing says which account it was in.
_DELETED = "deleted"


def enabled() -> bool:
    from services.actions.monitor_verdict import monitors_are_actions

    return (os.getenv("AUTO_MONITORS_ENABLED") or "true").strip().lower() != "false" and monitors_are_actions()


def is_its_run(state: Any) -> bool:
    """Whether this is the run that makes monitors after discovery."""
    meta = getattr(state, "trigger_metadata", None) or {}
    return bool(getattr(state, "is_background", False)) and meta.get("source") == SOURCE


PROMPT = """# AUTOMATIC MONITORS

Your goal: no blind spots. Every system this organization runs should have something that
notices when it breaks. Find what nothing watches, and watch it with a monitor.

## STEP 1: LIST THE ASSETS
- read_memory(category='infrastructure', title='Infrastructure Context') for the map discovery wrote.
- If a service graph tool is available (list_services), use it too.
- For on-prem Kubernetes, call get_connected_clusters first and pass its cluster_id to
  on_prem_kubectl. The cluster's display name is not its id.
- For a connected laptop, call get_laptop_tools first: it lists the programs (aws, kubectl,
  gh) and the profiles and clusters in scope. Read through laptop_exec.
- Confirm against the live systems with read-only commands (cloud_exec, on_prem_kubectl,
  laptop_exec, the integration tools): services and deployments, databases, caches, queues, load balancers and
  endpoints, scheduled jobs, certificates, nodes.

## STEP 2: FIND WHAT ALREADY WATCHES EACH ONE
- The provider's own monitoring: query_datadog(resource_type='monitors'); CloudWatch alarms
  (cloud_exec('aws', 'cloudwatch describe-alarms ...')); GCP alert policies
  (cloud_exec('gcp', 'alpha monitoring policies list ...')); Azure metric alerts
  (cloud_exec('azure', 'monitor metrics alert list ...')); Grafana, Dynatrace, New Relic and
  other connected tools where they can list their rules.
- Aurora's own monitors: manage_alert(op='list'). One marked by_discovery was made by a run like
  this one, in the account shown, and watches a whole system: `parts` names what of it has a monitor
  of its own. `deleted` names the ones a person deleted, each with the account
  it was in (empty when nothing says): never make that one again, under any name. The same name in
  another account is another system.

An alert covers a failure only if it can actually fire: it is not muted or disabled, it
watches a metric or log that still exists, and it notifies someone. A muted, broken or
unrouted alert is a blind spot. Compare what each one watches, not only its name: an alarm
named after a service may watch something else, and one with another name may cover it.

## STEP 3: CLOSE THE GAPS
A system is what a team here would name as one thing: a product or service, with everything that
exists only for it (its workloads, databases, caches, queues, jobs, domains). Something several
systems share, such as a common cluster or database, is a system too.
For each system nothing watches, call manage_alert(op='create') once: one monitor per system.
After this run Aurora studies each system in depth and makes a monitor for each of its parts
itself. So do not make monitors for the parts, and never one per kind of failure.
- asset: the bare service name exactly as incidents name it. When a system of the same name runs
  in two accounts, each gets its own monitor: the second is named with its account, such as
  'checkout (222222222222)'.
- watch: one plain sentence saying what must keep working for the people who use it, such as
  "Customers must be able to complete a checkout."
- account: the cloud account, project, subscription or cluster it runs in, by its id.
- why: one short plain sentence for the teammates who will read it in Slack: what the system
  is, and what of it nothing watched. At most 25 words. Only what the watch sentence covers.
  No commands, counts, ids or timestamps.
Skip a system that did no real work in the last 7 days (no requests, no jobs run, nothing
written): it is idle. Check this in its metrics or logs, do not assume it.
A scheduled job is judged by its schedule, not by those 7 days: one that should have run by now
and did not has stopped, it is not idle. It gets a monitor, and its why says when it last ran.
Never make a monitor in an account or cluster you could not read in this run (an agent that
is offline, access denied): it could not be checked. Report it as unreadable instead.
Aurora's own monitors may use at most half of the checks this organization can have; a create past
that is answered "skipped". Make at most %(max_new)d in this run: what customers use first (and the data stores under it), then
security (one per cloud account, with asset '<provider> <account> security', such as
'AWS 123456789012 security': databases, storage, networks or
keys open to the public), then internal tooling.
You can only make monitors here. Changing, muting or deleting one is refused.

## STEP 4: REPORT
End with one call to %(report)s:
- idle: the systems you skipped as idle, each with what showed it in a few plain words
  ("0 messages in 7 days"). Only systems that exist: leave out one you could not find.
- gone: the asset of each by_discovery monitor whose service no longer exists. Only when you
  listed what runs in its account in this run and the service was not there.
- seen: the asset of each by_discovery monitor whose service you saw running in this run. Leave out
  one you did not look at.
- found: how many systems you found in all, the idle ones included.
- covered: how many of those already had an alert that can fire, in a connected tool or in Aurora.
- unreadable: each account or cluster you could not read in this run: its id alone, written as
  manage_alert listed it when it did, with no reason. A service there is not gone: Aurora lost access.
- read: each account or cluster you did read in this run: its id alone.

## RULES
- This run has no terminal and no SSH, whatever other instructions say. Make no monitor on what only they
  could reach: you could not read it.
- Never run a command that changes anything. Never open PRs. Write no memory.
- Only describe infrastructure you actually found. If nothing is connected that you can read,
  call %(report)s with empty lists and stop."""


def prompt() -> str:
    return PROMPT % {"max_new": MAX_NEW_PER_RUN, "report": REPORT_TOOL}


def share() -> int:
    """How many checks the monitors Aurora set up by itself may have in one organization: half of what the
    organization may have, so that a monitor a person makes still gets its own. Never less than one monitor needs."""
    from services.actions import monitor_checks

    return max(monitor_checks.MAX_CHECKS, monitor_checks.MAX_CHECKS_PER_ORG // 2)


def used(cur, org_id: str) -> int:
    """How much of that share is taken, when one more system is to be made. One whose list is not saved yet counts as
    a full one, so that it has room when it is; a paused one runs no checks and counts nothing."""
    from services.actions import monitor_checks

    cur.execute(
        "SELECT COALESCE(SUM(CASE WHEN c.state = %s THEN jsonb_array_length(c.commands) ELSE %s END), 0) "
        "FROM auto_monitors m JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id AND a.enabled "
        "LEFT JOIN monitor_checks c ON c.action_id = a.id "
        "WHERE m.org_id = %s AND m.kind = %s",
        (monitor_checks.STATE_READY, monitor_checks.MAX_CHECKS, org_id, _MONITOR))
    return int(cur.fetchone()[0])


def room_left(cur, org_id: str, besides: str, part_of: str = "") -> int:
    """How much of that share the list of the monitor *besides* may have. Only lists that are saved count: systems that
    are still to be studied would otherwise hold all of it, and none of them would get its parts. For a part,
    *part_of*: its system, whose own list keeps a place while it is to come, of half the share at most."""
    from services.actions import monitor_checks

    cur.execute(
        "SELECT COALESCE(SUM(CASE WHEN c.state = %s THEN jsonb_array_length(c.commands) WHEN a.id::text = %s THEN %s ELSE 0 END), 0) "
        "FROM auto_monitors m JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id AND a.enabled "
        "LEFT JOIN monitor_checks c ON c.action_id = a.id "
        "WHERE m.org_id = %s AND m.kind = %s AND a.id::text <> %s",
        (monitor_checks.STATE_READY, part_of, min(monitor_checks.MAX_CHECKS, share() // 2), org_id, _MONITOR, besides))
    return share() - int(cur.fetchone()[0])


def made_by_aurora(cur, org_id: str, action_id: str) -> bool:
    cur.execute("SELECT 1 FROM auto_monitors WHERE org_id = %s AND kind = %s AND action_id::text = %s",
                (org_id, _MONITOR, str(action_id)))
    return cur.fetchone() is not None


def note_no_room(cur, org_id: str, action_id: str, no_room: bool) -> None:
    """Keep on the row of a monitor Aurora made that there was no room for its own list, or that there was again: a chat
    that asks is told (last_run). One that has a list keeps it, so nothing is noted when a longer one does not fit."""
    cur.execute("UPDATE auto_monitors SET details = details || %s::jsonb WHERE org_id = %s AND kind = %s AND action_id::text = %s "
                "AND (details @> '{\"no_room\": true}') <> %s AND NOT (%s AND EXISTS (SELECT 1 FROM monitor_checks c "
                "WHERE c.action_id = auto_monitors.action_id AND c.org_id = auto_monitors.org_id AND c.state = 'ready'))",
                (json.dumps({"no_room": no_room}), org_id, _MONITOR, str(action_id), no_room, no_room))


def _full(cur, org_id: str) -> bool:
    """Whether the share has no room for one more system."""
    from services.actions import monitor_checks

    return used(cur, org_id) + monitor_checks.MAX_CHECKS > share()


# --- what the run's tools write. *cur* has the org set for row security. -------------------------

def known(cur, org_id: str) -> Tuple[Dict[str, Dict[str, str]], List[Dict[str, str]]]:
    """({monitor id: {account, why, system}} for the monitors Aurora made, [{asset, account} of each monitor
    a person deleted, made by Aurora or by hand]). *system*: the id of the monitor this one is a part of, or ''."""
    cur.execute(
        "SELECT m.service, m.account, a.id, m.why, m.parent_id FROM auto_monitors m "
        "LEFT JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
        "WHERE m.org_id = %s AND m.kind IN (%s, %s) ORDER BY m.service", (org_id, _MONITOR, _DELETED))
    rows = cur.fetchall()
    return ({str(r[2]): {"account": r[1] or "", "why": r[3] or "", "system": str(r[4] or "")} for r in rows if r[2]},
            [{"asset": r[0], "account": r[1] or ""} for r in rows if not r[2]])


def last_run(cur, org_id: str) -> Optional[Dict[str, Any]]:
    """How the latest run of this org stands, for a chat that is asked about it: the model does not
    see the result that run added to the conversation. None when there was none."""
    # Which chat is a run is read from this table, which only the server writes: a chat's owner can
    # write anything into its ui_state.
    cur.execute(
        "SELECT m.session_id, s.status, s.updated_at, m.answer, m.details FROM auto_monitors m "
        "LEFT JOIN chat_sessions s ON s.id = m.session_id AND s.org_id = m.org_id "
        "WHERE m.org_id = %s AND m.kind = %s ORDER BY m.created_at DESC LIMIT 1", (org_id, _RUN))
    row = cur.fetchone()
    # The hold on the org says a run is queued or going. A run whose worker died stays "in_progress"
    # on its chat, so the chat is believed only when Redis cannot say.
    held = _is_held(org_id)
    if held or (held is None and row and row[1] == "in_progress"):
        return {"state": "running"}
    if not row:
        return None
    cur.execute("SELECT kind, service, why FROM auto_monitors WHERE org_id = %s AND session_id = %s "
                "ORDER BY created_at, service", (org_id, row[0]))
    made, idle, unreadable = _sorted(cur.fetchall())
    return {"state": "finished", "at": row[2].isoformat() if row[2] else "",
            "result": result_text(made, idle, unreadable, row[3] == _ENDED_OK, _full(cur, org_id), row[4]),
            **_left_out(cur, org_id)}


def _left_out(cur, org_id: str) -> Dict[str, Any]:
    """What got no checks for want of room: the parts of systems, which then have no monitor (monitor_parts.py), and the
    monitors whose own list did not fit."""
    cur.execute("SELECT a.name, m.details->'left_out' FROM auto_monitors m JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
                "WHERE m.org_id = %s AND m.kind = %s AND jsonb_array_length(COALESCE(m.details->'left_out', '[]'::jsonb)) > 0 "
                "ORDER BY a.name", (org_id, _MONITOR))
    systems = [{"system": name, "parts": parts} for name, parts in cur.fetchall()]
    cur.execute("SELECT a.name FROM auto_monitors m JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id AND a.enabled "
                "WHERE m.org_id = %s AND m.kind = %s AND m.details @> '{\"no_room\": true}' ORDER BY a.name", (org_id, _MONITOR))
    bare = [row[0] for row in cur.fetchall()]
    return {**({"parts_without_a_monitor": systems,
                "why_without": "There was no room for them or for their checks. Each is still looked at once a day with its "
                               "system. Aurora does not try again by itself."} if systems else {}),
            **({"monitors_without_checks": bare,
                "why_no_checks": "There was no room for the checks that run between their runs. Each still runs on its "
                                 "schedule, and gets its checks after a run that finds room."} if bare else {})}


def _sorted(rows) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]], List[str]]:
    """(made, idle, unreadable) from one run's rows of (kind, service, why)."""
    return ([(r[1], r[2] or "") for r in rows if r[0] == _MONITOR], [(r[1], r[2] or "") for r in rows if r[0] == _IDLE],
            [r[1] for r in rows if r[0] == _UNREADABLE])


def _same_place(has: Any, given: Any) -> bool:
    """Whether two spellings of an account name one place. Also when either says nothing."""
    has, given = _words(_line(has, 255)), _words(_line(given, 255))
    # Either may be the longer spelling ("aws 111" and "111"), as in report().
    if not has.strip() or not given.strip() or has in given or given in has:
        return True
    # "aws 111111111111" and "111111111111 (us-east-1)": neither holds the other, and both name one account.
    # Only a number that is a word by itself: shop-prod-123456 and shop-test-123456 are two projects.
    return bool(_account_numbers(has) & _account_numbers(given))


# An Azure subscription's id.
_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _account_numbers(words: str) -> set:
    return {word for word in words.split() if (len(word) >= 6 and word.isdigit()) or _UUID.fullmatch(word)}


def _among(place: str, named: Any) -> bool:
    """Whether one of *named* is this place. A name that says nothing is no place."""
    return bool(_words(place).strip()) and any(_words(name).strip() and _same_place(place, name) for name in named)


def _bare(service: str) -> str:
    """The name without its account: 'checkout (222222222222)' is how the second 'checkout' is named."""
    return service.split(" (")[0] if service.endswith(")") else service


def _made_before(cur, org_id: str, service: str, account: str) -> Optional[str]:
    """Why *service* is not made again: Aurora made it before, or a person deleted the one they had made."""
    bare = _bare(service)
    # The name is the model's or a person's: a % or _ in it is no wildcard.
    starts = re.sub(r"([\\%_])", r"\\\1", bare) + " (%"
    cur.execute("SELECT kind, service, account FROM auto_monitors WHERE org_id = %s AND kind IN (%s, %s) "
                "AND (lower(service) = lower(%s) OR lower(service) LIKE lower(%s)) ORDER BY created_at, service",
                (org_id, _MONITOR, _DELETED, bare, starts))
    name_it = None
    for kind, name, was_in in cur.fetchall():
        if _bare(name).lower() != bare.lower():
            continue
        same_name = name.lower() == service.lower()
        if was_in.strip() and account.strip():
            if _same_place(was_in, account):
                return "Aurora already made a monitor on this, as '%s'. It is not made again." % name
            if same_name:
                # Not the last word: another row may say that the one in this account was made too.
                name_it = ("Aurora made a monitor named '%s' before, for the one in %s, and a person deleted or kept it. If "
                           "the one in %s is another system, make its monitor with the account in the asset, such as '%s (%s)'."
                           % (name, was_in, _line(account, 80), service, _line(account, 80)))
        elif same_name:
            return _NOT_AGAIN[kind]
    return name_it


_NOT_AGAIN = {
    _MONITOR: "Aurora made a monitor on this before, and a person deleted or kept it. It is not made again.",
    _DELETED: "A person made a monitor on this before, and a person deleted it. It is not made again.",
}


def _parts_of(cur, org_id: str, action_id: str) -> List[str]:
    """The ids of the monitors of this system's parts that still exist."""
    cur.execute("SELECT a.id::text FROM auto_monitors m JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
                "WHERE m.org_id = %s AND m.kind = %s AND m.parent_id = %s ORDER BY a.name", (org_id, _MONITOR, action_id))
    return [row[0] for row in cur.fetchall()]


def _delete_monitors(cur, org_id: str, action_ids: List[str]) -> None:
    cur.execute("DELETE FROM actions WHERE org_id = %s AND id::text = ANY(%s) AND trigger_config->>'monitor' = 'true'",
                (org_id, action_ids))


def parts_count(cur, org_id: str, action_id: str) -> int:
    """How many monitors of its parts a delete of this monitor takes with it."""
    return len(_parts_of(cur, org_id, action_id))


def deleted_by_hand(cur, org_id: str, action_id: str, user_id: str) -> Tuple[int, List[str]]:
    """Remember a monitor a person is about to delete, so that no run makes it again. Called before the delete,
    in its transaction. One Aurora made has its row already, and an action that is no monitor leaves none.
    The monitors of a system's parts are deleted here, and remembered by their rows. Returns how many, and the
    incidents that were closed with them, for announce_closed once the caller has committed.

    Whether or not the feature is on: switched on later, it must know. A delete never fails because the
    memory of it could not be written.
    """
    cur.execute("SAVEPOINT deleted_by_hand")
    try:
        # Held first: a study that is saving a part of this system (monitor_parts.save_part) ends before its parts are read.
        # Always by the organization too: a database user that is a superuser passes row security.
        cur.execute("SELECT 1 FROM actions WHERE id = %s AND org_id = %s FOR UPDATE", (action_id, org_id))
        cur.execute(
            "INSERT INTO auto_monitors (org_id, kind, service) SELECT a.org_id, %s, a.name FROM actions a "
            "WHERE a.id = %s AND a.org_id = %s AND a.trigger_config->>'monitor' = 'true' AND NOT EXISTS ("
            "SELECT 1 FROM auto_monitors m WHERE m.org_id = a.org_id AND m.kind = %s AND m.action_id = a.id) "
            "ON CONFLICT DO NOTHING", (_DELETED, action_id, org_id, _MONITOR))
        parts = _parts_of(cur, org_id, action_id)
    except Exception:
        logger.exception("%s Could not remember that a person deleted monitor %s", _LOG, sanitize(action_id))
        cur.execute("ROLLBACK TO SAVEPOINT deleted_by_hand")
        return 0, []
    closed = _close_incidents_of(cur, org_id, user_id, action_id, parts)
    if parts:
        _delete_monitors(cur, org_id, parts)
    return len(parts), closed


def _close_incidents_of(cur, org_id: str, user_id: str, action_id: str, parts: List[str]) -> List[str]:
    """Close what a monitor Aurora made, and its parts, have open: with them goes what links them to it. Returns the
    ids. A monitor a person made keeps its incident, as before. The delete goes on when this fails."""
    from services.actions import monitor_incidents

    cur.execute("SAVEPOINT close_incidents")
    try:
        cur.execute("SELECT COALESCE(parent_id, action_id)::text FROM auto_monitors WHERE org_id = %s AND kind = %s "
                    "AND action_id::text = %s", (org_id, _MONITOR, str(action_id)))
        row = cur.fetchone()
        if not row:
            return []
        closed = [monitor_incidents.close_for_deleted(cur, org_id, user_id, each, system=row[0])
                  for each in [str(action_id)] + parts]
        return [incident for incident in closed if incident]
    except Exception:
        logger.exception("%s Could not close the incidents of monitor %s", _LOG, sanitize(action_id))
        cur.execute("ROLLBACK TO SAVEPOINT close_incidents")
        return []


def announce_closed(user_id: str, org_id: str, incidents: List[str]) -> None:
    """Tell open pages about them, after the commit. Never raises."""
    from services.actions import monitor_incidents

    for incident in incidents:
        monitor_incidents.announce_closed(user_id, org_id, incident)


def refusal(cur, org_id: str, session_id: str, service: str, account: str = "") -> Optional[str]:
    """Why this run may not make a monitor on *service* in *account*, or None. Called under the org's make-monitor lock."""
    before = _made_before(cur, org_id, service, account)
    if before:
        return before
    cur.execute("SELECT COUNT(*) FROM auto_monitors WHERE org_id = %s AND kind = %s AND session_id = %s "
                "AND parent_id IS NULL", (org_id, _MONITOR, session_id))
    if cur.fetchone()[0] >= MAX_NEW_PER_RUN:
        return "This run has made its %d monitors. The rest wait for the next run." % MAX_NEW_PER_RUN
    if _full(cur, org_id):
        return ("The %d checks Aurora's own monitors may have in this organization leave no room for one more system. "
                "Make no more in this run." % share())
    return None


def elsewhere(cur, org_id: str, action_id: str, account: str) -> Optional[str]:
    """The account of the monitor Aurora made as *action_id*, when it is not *account*: the run found a system
    of the same name somewhere else. None when it is the same one, or nothing says where the monitor's is."""
    cur.execute("SELECT account FROM auto_monitors WHERE org_id = %s AND kind = %s AND action_id = %s",
                (org_id, _MONITOR, action_id))
    row = cur.fetchone()
    return None if not row or _same_place(row[0], account) else row[0]


def record(cur, org_id: str, session_id: str, service: str, account: str, why: str, action_id: str) -> None:
    cur.execute(
        "INSERT INTO auto_monitors (org_id, kind, service, account, why, action_id, session_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (org_id, _MONITOR, service, _line(account, 255), _line(why, _WHY_CHARS), action_id, session_id))


def _words(text: Any) -> str:
    """Lower case, padded, punctuation between words dropped: an id is then found as a whole word only."""
    return " %s " % " ".join(word.strip(".") for word in re.sub(r"[^\w.\-/]+", " ", str(text or "").lower()).split())


def began(user_id: str, session_id: str) -> None:
    """Note the run's chat, so that what is told about "the latest run" rests on nothing a person can write."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        cur.execute("INSERT INTO auto_monitors (org_id, kind, service, session_id) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING", (org_id, _RUN, session_id, session_id))
        conn.commit()


def ended_ok(user_id: str, session_id: str) -> bool:
    """Whether the run did its work to the end, which is then kept: it reported what it found.

    A chat whose model call failed ends without an error and without that report.
    """
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        cur.execute("UPDATE auto_monitors SET answer = %s WHERE org_id = %s AND kind = %s AND session_id = %s AND answer = %s",
                    (_ENDED_OK, org_id, _RUN, session_id, _REPORTED))
        done = bool(cur.rowcount)
        conn.commit()
    return done


def _line(text: Any, limit: int) -> str:
    """One line that Postgres can store, cut at a word when it is too long."""
    line = " ".join(str(text or "").replace("\x00", "").split())
    if len(line) <= limit:
        return line
    cut = line[:limit - 1]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "\u2026"


def _keep_idle(cur, org_id: str, session_id: str, idle: List[Any]) -> set:
    """Store the services a run skipped as idle, each once. Returns their names."""
    kept = set()
    for item in idle[:_IDLE_KEPT]:
        item = item if isinstance(item, dict) else {"service": item}
        name = _line(item.get("service"), 255)
        if name and name.lower() not in kept:
            kept.add(name.lower())
            # Postgres may fold a letter's case where Python did not: the second spelling is the same service.
            cur.execute("INSERT INTO auto_monitors (org_id, kind, service, why, session_id) VALUES (%s, %s, %s, %s, %s) "
                        "ON CONFLICT DO NOTHING", (org_id, _IDLE, name, _line(item.get("why"), _WHY_CHARS), session_id))
    return kept


def _places_read(cur, org_id: str, read: Any, found: set) -> List[str]:
    """Where this run could read: what it says it read, and the accounts of the systems it saw."""
    cur.execute("SELECT m.account FROM auto_monitors m JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
                "WHERE m.org_id = %s AND m.kind = %s AND m.parent_id IS NULL AND (lower(m.service) = ANY(%s) OR lower(a.name) = ANY(%s))",
                (org_id, _MONITOR, list(found), list(found)))
    return [_line(name, 255) for name in read] + [row[0] for row in cur.fetchall()]


def _keep_unreadable(cur, org_id: str, session_id: str, unreadable: List[str], places_read: List[str]) -> None:
    """Store the accounts this run could not read, so that the people who read the post know what was not looked at.

    The channel hears of each once (after_run) until it could be read in between: a run that says nothing about
    an account it was told of leaves that row as it is, with the run that wrote it.
    """
    cur.execute("SELECT id::text, service, asked_at FROM auto_monitors WHERE org_id = %s AND kind = %s AND asked_at IS NOT NULL "
                "ORDER BY asked_at DESC, service", (org_id, _UNREADABLE))
    told = cur.fetchall()
    names = sorted({_line(name, _IDLE_WHY_CHARS) for name in unreadable} - {""})[:_IDLE_KEPT]
    stay = [row_id for row_id, name, _ in told if not _among(name, names) and not _among(name, places_read)]
    cur.execute("DELETE FROM auto_monitors WHERE org_id = %s AND kind = %s AND NOT id::text = ANY(%s)",
                (org_id, _UNREADABLE, stay[:_IDLE_KEPT - len(names)]))
    for name in names:
        at = next((at for _, before, at in told if _among(name, [before])), None)
        cur.execute("INSERT INTO auto_monitors (org_id, kind, service, session_id, asked_at) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING", (org_id, _UNREADABLE, name, session_id, at))


def report(cur, org_id: str, session_id: str, idle: List[Dict[str, Any]], gone: List[str],
           unreadable: List[str], seen: Tuple[str, ...] = (), read: Tuple[str, ...] = (),
           counts: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """Keep what the run skipped as idle, and count a miss for each monitor whose service is gone.

    A miss count is cleared only for a service the run says it saw: a run that read nothing, or
    did not look, says nothing about it. *read*: the accounts it could read (_keep_unreadable).
    *counts*: how many systems it found, and how many of them already had an alert (result_text).
    Only systems are missed or seen: a part goes with its system.
    """
    cur.execute("UPDATE auto_monitors SET answer = %s, details = %s::jsonb WHERE org_id = %s AND kind = %s "
                "AND session_id = %s AND answer IS NULL",
                (_REPORTED, json.dumps(counts or {}), org_id, _RUN, session_id))
    cur.execute("DELETE FROM auto_monitors WHERE org_id = %s AND kind = %s", (org_id, _IDLE))
    kept = _keep_idle(cur, org_id, session_id, idle)
    missing = {_line(name, 255).lower() for name in gone}
    found = {_line(name, 255).lower() for name in seen} - missing
    # By whole words: account "1" is not in "cluster-10".
    unread = {_words(_line(name, 255)) for name in unreadable}
    _keep_unreadable(cur, org_id, session_id, unreadable, _places_read(cur, org_id, read, found))
    cur.execute(
        "SELECT m.id, m.service, m.account, a.name FROM auto_monitors m JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
        "WHERE m.org_id = %s AND m.kind = %s AND m.parent_id IS NULL AND m.answer IS NULL", (org_id, _MONITOR))
    counted = 0
    for row_id, service, account, name in cur.fetchall():
        # Lost access is not a service that is gone: neither counted nor cleared. The id may come with other words.
        # Either may be the longer spelling ("aws 111" and "111").
        if account and any(_words(account) in said or said in _words(account) for said in unread):
            continue
        # The run knows the monitor by the name it has now, which a person may have changed.
        names = {service.lower(), (name or "").lower()}
        if names & missing:
            cur.execute(
                # However far apart discovery runs (its interval is the org's to set), the second miss asks: only a
                # run that saw the service again takes a miss back.
                "UPDATE auto_monitors SET missed_at = NOW(), missed = missed + 1 WHERE id = %s AND org_id = %s "
                "AND (missed_at IS NULL OR missed_at < NOW() - %s * INTERVAL '1 hour')",
                (row_id, org_id, _HOURS_APART))
            counted += cur.rowcount
        elif names & found:
            # Found again: a question still open is void (decide refuses either answer), and it may be asked anew.
            cur.execute("UPDATE auto_monitors SET missed = 0, missed_at = NULL, asked_at = NULL "
                        "WHERE id = %s AND org_id = %s AND missed > 0", (row_id, org_id))
    return {"status": "saved", "idle": len(kept), "gone_counted": counted}


# --- starting the run ---------------------------------------------------------------------------

def _lock_key(org_id: str) -> str:
    return "auto-monitors:run:%s" % org_id


def owner(org_id: str) -> Optional[str]:
    """The admin the monitors belong to: the org's first who may write actions."""
    from utils.auth import ROLE_ADMIN
    from utils.auth.enforcer import enforce_with_reload
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE org_id = %s AND role = %s ORDER BY created_at, id", (org_id, ROLE_ADMIN))
        admins = [str(row[0]) for row in cur.fetchall()]
    return next((admin for admin in admins if enforce_with_reload(admin, org_id, "actions", "write")), None)


STARTED, OFF, RUNNING, NO_OWNER, TOO_MANY = "started", "off", "running", "no_owner", "too_many"


def _too_many(user_id: str, redis: Any) -> bool:
    """A run a person starts counts against what they may start, as their other background runs do."""
    from chat.intake_limit import consume_background_chat_slot

    return redis is not None and not consume_background_chat_slot(user_id, redis)


def start(user_id: str, asked: bool = False, reply: Optional[Dict[str, Any]] = None, by: str = "") -> str:
    """Start the run for this user's org: STARTED, or OFF, RUNNING (one is going), NO_OWNER (no admin can own
    monitors) or TOO_MANY (this person started too many background runs in the last minutes).

    *asked*: a person asked for it, and discovery did not just finish. Either way the run is Aurora's
    own (neither trigger is a person's in utils/run_identity.py): it runs as an admin the asker may
    not be, so it gets Aurora's connector access and not that admin's. An asked run reads only what
    that person may read as well (asked_by, utils/auth/connector_access.run_access).
    *by*: the person whose doing the discovery was (they ran it by hand, or connected something).
    The run after it is held to what they may read in the same way.
    *reply*: where that person asked (user_id, session_id, source and the source's own address), so
    that the result goes back there. A started run writes its name into it as "run".
    """
    if not enabled():
        return OFF
    from chat.investigation_timeout import investigation_timeout_seconds
    from utils.auth.stateless_auth import get_org_id_for_user
    from utils.cache.redis_client import get_redis_client

    org_id = get_org_id_for_user(user_id)
    runs_as = owner(org_id) if org_id else None
    if not runs_as:
        logger.warning("%s No admin in org %s can own monitors; nothing started", _LOG, sanitize(org_id))
        return NO_OWNER
    redis = get_redis_client()
    if redis is not None and redis.exists(_lock_key(org_id)):
        return RUNNING
    if asked and _too_many(user_id, redis):
        return TOO_MANY
    # One run per org: two would each make their ten. This hold covers the wait in the queue; held() takes over, and
    # takes a free key too, so a short one is safe. A run lost in the queue holds the org no longer than this.
    # Its value names the run, so a run that waited longer than this stops when another has the org by then.
    hold = uuid.uuid4().hex
    if redis is not None and not redis.set(_lock_key(org_id), hold, nx=True,
                                           ex=min(investigation_timeout_seconds() + 60, _QUEUED_SECONDS)):
        return RUNNING
    if reply is not None:
        # The run's name, for the one who asked: its result carries the same (_answer).
        reply["run"] = hold
    try:
        from chat.background.prediscovery_task import run_auto_monitors

        # Someone who asked is waiting for the answer: their run does not queue behind hours of
        # background jobs (a Slack description backfill holds hundreds). Discovery's own run can wait.
        run_auto_monitors.apply_async(
            kwargs={"user_id": runs_as, "trigger": ASKED if asked else AFTER_DISCOVERY, "reply": reply,
                    "org_id": org_id, "hold": hold, "asked_by": str((reply or {}).get("user_id") or by or "")},
            **({"queue": _WAITED_ON_QUEUE} if asked else {}))
    except Exception:
        finished(org_id, hold)
        raise
    return STARTED


def _is_held(org_id: str) -> Optional[bool]:
    """Whether a run is queued or going for the org. None when Redis cannot say."""
    from utils.cache.redis_client import get_redis_client

    try:
        redis = get_redis_client()
        return None if redis is None else bool(redis.exists(_lock_key(org_id)))
    except Exception:
        logger.exception("%s Could not read the run of org %s", _LOG, sanitize(org_id))
        return None


def _hold(org_id: Optional[str], hold: str) -> bool:
    """Take or renew the org's hold for this run. False when another run has it. True when Redis cannot say:
    a run is not given up for that."""
    from utils.cache.redis_client import get_redis_client

    try:
        redis = get_redis_client()
        if redis is None or not org_id:
            return True
        # Free (this run waited in the queue past its first hold, or a beat came late): take it if nobody has.
        if redis.set(_lock_key(org_id), hold, nx=True, ex=_HOLD_SECONDS):
            return True
        if redis.get(_lock_key(org_id)) != hold:
            return False
        redis.expire(_lock_key(org_id), _HOLD_SECONDS)
        return True
    except Exception:
        logger.exception("%s Could not renew the run of org %s", _LOG, sanitize(org_id))
        return True


def taken_over(org_id: Optional[str], hold: str) -> bool:
    """Whether another run has the org now (this one's hold ran out: Redis restarted, or its beats came too
    late). Such a run makes and reports nothing more. False when Redis cannot say, as in _hold."""
    from utils.cache.redis_client import get_redis_client

    if not org_id or not hold:
        return False
    try:
        redis = get_redis_client()
        if redis is None:
            return False
        has = redis.get(_lock_key(org_id))
        return has is not None and has != hold
    except Exception:
        logger.exception("%s Could not read the run of org %s", _LOG, sanitize(org_id))
        return False


TAKEN_OVER = {"status": "stopped", "why": "Another run has taken over for this organization. Stop here: make no "
                                          "more monitors and do not report."}


@contextmanager
def held(org_id: Optional[str], hold: str):
    """Hold the org for as long as the run goes, and no longer. Yields False when another run has the org:
    this one must then do nothing.

    start() holds it for the wait in the queue. From here a beat renews a short hold, so a run
    whose worker died frees the org within minutes: the next ask starts a run and is not told for
    an hour that one is going.
    """
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(_HOLD_BEAT_SECONDS):
            _hold(org_id, hold)
            if stop.is_set():
                # The run ended while this beat was in Redis: its hold must not outlive the run.
                finished(org_id, hold)

    if not _hold(org_id, hold):
        yield False
        return
    thread = threading.Thread(target=beat, name="auto-monitors-hold", daemon=True)
    thread.start()
    try:
        yield True
    finally:
        stop.set()
        thread.join(timeout=5)


def finished(org_id: Optional[str], hold: str) -> None:
    """The run is over, however it ended: the next one may start. Only the run that has the org frees it."""
    from utils.cache.redis_client import get_redis_client

    try:
        redis = get_redis_client()
        if redis is not None and org_id and redis.get(_lock_key(org_id)) == hold:
            redis.delete(_lock_key(org_id))
    except Exception:
        logger.exception("%s Could not free the run of org %s", _LOG, sanitize(org_id))


# --- Slack, by code ------------------------------------------------------------------------------

def _count(number: int) -> str:
    return "a monitor" if number == 1 else "%d monitors" % number


def unreadable_text(unreadable: List[str]) -> str:
    """The post of a run that could not read an account the channel has not heard about."""
    from utils.notifications.slack_threading import escape_mrkdwn

    return ("Aurora could not read %s when it looked for what nothing watches. It set up no monitor there, and it "
            "cannot tell whether what it watches there still runs. Check that connection in Aurora. Aurora says this "
            "once, and again only after it could read %s in between."
            % (", ".join("*%s*" % escape_mrkdwn(name) for name in unreadable), "it" if len(unreadable) == 1 else "them"))


def _found_text(made: int, details: Optional[Dict[str, Any]]) -> str:
    """How many systems the run found and how many had an alert already, or '' when its numbers cannot both be right."""
    found, covered = ((details or {}).get(key) for key in ("found", "covered"))
    if not isinstance(found, int) or not isinstance(covered, int) or covered < 0 or found < 1 or found < covered + made:
        return ""
    had = "None of them" if not covered else "%d of them already" % covered
    return "I found %d system%s. %s had a working alert. " % (found, "" if found == 1 else "s", had)


def _set_up_text(made: List[Tuple[str, str]]) -> str:
    from services.actions import monitor_parts

    one = len(made) == 1
    said = "I set up %s: %s. " % (_count(len(made)), ", ".join(name for name, _ in made))
    if not monitor_parts.makes_parts():
        return said + "%s on the Monitoring page." % ("It is" if one else "They are")
    return said + ("I now study %s and add a monitor for each of its parts. They show on the Monitoring page as %s study ends: "
                   "%s about half an hour%s." % (
                       ("it", "the", "that can take", "") if one else
                       ("each one", "each", "the first within", ", all of them can take a few hours")))


def result_text(made: List[Tuple[str, str]], idle: List[Tuple[str, str]], unreadable: List[str], finished_ok: bool,
                full: bool = False, details: Optional[Dict[str, Any]] = None) -> str:
    """What came of a run, in plain words, for the person who asked: it goes to their chat, or to their phone.
    *full*: the checks Aurora's own monitors may have (share()) leave no room for one more system. *details*: the run's counts."""
    if made:
        said = _found_text(len(made), details) + _set_up_text(made)
        if len(made) >= MAX_NEW_PER_RUN and not full:
            said += " That is the most I set up in one go: ask again for the rest."
    elif finished_ok and full:
        said = _found_text(0, details) + "I set up no new monitor."
    elif finished_ok:
        found = _found_text(0, details)
        said = (found + "Nothing needs a new monitor." if found else
                "I looked at what is connected and found nothing that needs a new monitor.")
    else:
        return "I could not finish looking for what nothing watches, and set up no monitor. Ask me again to retry."
    if not finished_ok and not full:
        said += " I could not finish, so there may be more: ask me again to go on."
    if full:
        said += (" The monitors I set up by myself may have %d checks here, and there is no room for one more. For more, "
                 "delete or pause one, or name the service and I will watch it." % share())
    if idle:
        said += " Left alone, no activity in 7 days: %s." % ", ".join(name for name, _ in idle)
    if unreadable:
        said += " Could not check: %s." % ", ".join(unreadable)
    return said


def gone_text(service: str, account: str = "", watch: str = "", parts: int = 0) -> str:
    """*parts*: how many monitors of its parts go with the one this asks about."""
    from utils.notifications.slack_threading import escape_mrkdwn

    where = " in %s" % escape_mrkdwn(account) if account else ""
    watches = "\nIts monitor watches: %s" % escape_mrkdwn(_line(watch, 200)) if watch else ""
    what, closes = "the monitor", "closes the incident it has open, unless another alert is attached to that one"
    if parts:
        what = "the monitor and %s" % ("the one of its part" if parts == 1 else "the %d of its parts" % parts)
        closes = "closes the incidents they have open, unless another alert is attached to one"
    return ("*%s*%s seems to be gone: Aurora looked for it twice, 20 hours or more apart, and did not find it.%s\nDelete %s? Delete also "
            "%s. Keep leaves %s running, and Aurora will not ask again."
            % (escape_mrkdwn(service), where, watches, what, closes, "them" if parts else "it"))


def _asked(column: str = "asked_at") -> str:
    """When the question was asked, as the name of that asking: a button carries it (gone_blocks)."""
    return "(EXTRACT(EPOCH FROM %s) * 1000000)::bigint" % column


def gone_blocks(row_id: str, service: str, account: str = "", watch: str = "", asked: str = "",
                parts: int = 0) -> List[Dict[str, Any]]:
    """*asked*: which asking these buttons belong to. The service may come back and go again, and the row is
    then asked about anew: the buttons of the earlier question must not answer the later one."""
    row_id = "%s:%s" % (row_id, asked) if asked else row_id
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": gone_text(service, account, watch, parts)}},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": ACTION_DELETE, "value": row_id, "style": "danger",
             "text": {"type": "plain_text", "text": "Delete"}},
            {"type": "button", "action_id": ACTION_KEEP, "value": row_id,
             "text": {"type": "plain_text", "text": "Keep"}},
        ]},
    ]


def person_name(user_id: str) -> str:
    """The person's name as teammates know it, or ''. users is not row-secured."""
    from utils.db.connection_pool import db_pool

    if not user_id:
        return ""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT COALESCE(NULLIF(name, ''), email) FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
        return _line(row[0], 80) if row and row[0] else ""
    except Exception:
        logger.exception("%s Could not read a person's name", _LOG)
        return ""


def _channel(user_id: str, org_id: Optional[str]) -> Tuple[Any, Optional[str]]:
    """(Slack client, incidents channel), or (None, None) when the posts are off or Slack has no channel."""
    from connectors.slack_connector.client import get_slack_client_for_user
    from utils.auth.stateless_auth import get_org_preference
    from utils.notifications.slack_notification_service import _get_incidents_channel_id

    try:
        # Strict: an org that turned the posts off must not get one because the read failed.
        if not org_id or not get_org_preference(org_id, PREFERENCE, default=True, strict=True):
            return None, None
        client = get_slack_client_for_user(user_id)
        channel = _get_incidents_channel_id(user_id, client) if client else None
        return (client, channel) if channel else (None, None)
    except Exception:
        logger.exception("%s Could not find where to post", _LOG)
        return None, None


def _read_run(user_id: str, session_id: str) -> Optional[Tuple[str, list, list, bool]]:
    """(org, the run's rows, the monitors to ask about, whether Aurora's share of the checks is used up), or
    None when it could not be read. A row's fourth part: the channel has not been told about it (an unreadable account). Its fifth: the run's counts."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
            if not org_id:
                return None
            cur.execute("SELECT kind, service, why, asked_at IS NULL, details FROM auto_monitors WHERE org_id = %s AND session_id = %s "
                        "ORDER BY created_at, service", (org_id, session_id))
            rows = cur.fetchall()
            full = _full(cur, org_id)
            cur.execute(
                "SELECT m.id, m.service, m.account, a.instructions, (SELECT COUNT(*) FROM auto_monitors p "
                "JOIN actions pa ON pa.id = p.action_id AND pa.org_id = p.org_id "
                "WHERE p.org_id = m.org_id AND p.kind = m.kind AND p.parent_id = m.action_id) FROM auto_monitors m "
                "JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
                "WHERE m.org_id = %s AND m.kind = %s AND m.parent_id IS NULL AND m.missed >= %s AND m.asked_at IS NULL AND m.answer IS NULL "
                "ORDER BY m.service", (org_id, _MONITOR, _MISSES_TO_ASK))
            return org_id, rows, [(str(r[0]), r[1], r[2] or "", r[3] or "", r[4]) for r in cur.fetchall()], full
    except Exception:
        logger.exception("%s Could not read what run %s made", _LOG, sanitize(session_id))
        return None


def after_run(user_id: str, session_id: str, reply: Optional[Dict[str, Any]] = None, finished_ok: bool = True,
              for_a_person: bool = False) -> None:
    """Answer whoever asked, tell the incidents channel which accounts could not be read, and ask there about services
    that are gone. Never raises. What the run made is not posted: a study follows, and the Monitoring page shows it.

    *for_a_person*: the run was held to what one person may read, so an account it could not read may be one
    Aurora can: the channel is not told that Aurora lost it."""
    read = _read_run(user_id, session_id)
    if not read:
        if reply:
            _answer(reply, result_text([], [], [], False))
        return
    org_id, rows, gone, full = read
    made, idle, unreadable = _sorted(rows)
    # An account that could not be read is worth a post, once: people would otherwise think everything is covered.
    untold = [] if for_a_person else [r[1] for r in rows if r[0] == _UNREADABLE and r[3]]
    if reply:
        counts = next((r[4] for r in rows if r[0] == _RUN), None)
        _answer(reply, result_text(made, idle, unreadable, finished_ok, full, counts))
    if not untold and not gone:
        return
    client, channel = _channel(user_id, org_id)
    if not channel:
        return
    if untold:
        _post(user_id, session_id, client, channel, unreadable_text(untold))
    _ask_each(user_id, client, channel, gone)


def _ask_each(user_id: str, client: Any, channel: str, gone: list) -> None:
    for row_id, service, account, watch, parts in gone:
        try:
            _ask(user_id, client, channel, row_id, service, account, watch, parts)
        except Exception:
            logger.exception("%s Could not ask about a service that is gone (%s)", _LOG, sanitize(row_id))


def _post(user_id: str, session_id: str, client: Any, channel: str, text: str) -> None:
    """Post which accounts the run could not read, and note that the channel heard of them."""
    try:
        client.send_message(channel=channel, text=text)
        _told(user_id, session_id)
    except Exception:
        logger.exception("%s Could not post what run %s could not read", _LOG, sanitize(session_id))


def _told(user_id: str, session_id: str) -> None:
    """The channel has heard which accounts this run could not read: the next runs do not repeat it (report)."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        cur.execute("UPDATE auto_monitors SET asked_at = NOW() WHERE org_id = %s AND kind = %s AND session_id = %s "
                    "AND asked_at IS NULL", (org_id, _UNREADABLE, session_id))
        conn.commit()


def asker_lost(org_id: Optional[str], asker: str, asked: bool) -> bool:
    """Whether the person a run is for has left the organization, or asked for it and may no longer change
    monitors. Read fresh: a run waits in a queue and then goes on for a while, and things change meanwhile."""
    from utils.auth.enforcer import enforce_with_reload
    from utils.auth.stateless_auth import get_org_id_for_user

    if not asker:
        return False
    return get_org_id_for_user(asker, fresh=True) != org_id or (
        asked and not enforce_with_reload(asker, org_id, "actions", "write"))


ASKER_LOST = {"status": "stopped", "why": "The person this run is for has left the organization or may no longer "
                                          "change monitors. Stop here: make no more monitors."}


def after_run_not_started(reply: Dict[str, Any], again: bool = True) -> None:
    """The run ended before it began (it was switched off meanwhile, or blocked): the person who asked still hears.

    *again*: whether asking again can help. Not when the run was refused (switched off, no budget, a role lost).
    """
    _answer(reply, result_text([], [], [], False) if again else
            "I could not start looking for what nothing watches, and set up no monitor.")


def _mark(reply: Dict[str, Any]) -> Any:
    """What marks a result in the chat: its run's name, or True for a run that has none."""
    return str(reply.get("run") or "") or True


def _answer(reply: Dict[str, Any], text: str) -> None:
    """Give the person who asked the result where they asked: in their chat, and by text or in their Slack thread."""
    try:
        from chat.background.task import _append_block_message

        from utils.auth.stateless_auth import get_org_id_for_user

        asker, session = str(reply.get("user_id") or ""), str(reply.get("session_id") or "")
        # The run took a while: someone who left the organization meanwhile is told nothing about it.
        # Read fresh: this worker's cache still has them where they were when the run began.
        if not asker or not reply.get("org_id") or get_org_id_for_user(asker, fresh=True) != reply["org_id"]:
            return
        if session:
            # Marked with its run, so that an open web chat knows this result from the turn's own messages and
            # from another run's result (client/src/lib/late-reply.ts).
            _append_block_message(session, asker, text, late_reply=_mark(reply))
        if reply.get("source") == "text" and reply.get("phone"):
            from utils.notifications import text_turns
            from utils.notifications.dispatcher import send_text_to_numbers

            # And a number that is no longer theirs, or was switched off, gets no text.
            if text_turns._still_theirs({"phone": reply["phone"], "user_id": asker}):
                send_text_to_numbers([reply["phone"]], _line(text, _TEXT_CHARS))
        elif reply.get("source") == "slack" and reply.get("channel"):
            from connectors.slack_connector.client import get_slack_client_for_user

            from utils.notifications.slack_threading import escape_mrkdwn

            client = get_slack_client_for_user(asker)
            if client:
                # The names in it come from the infrastructure: in Slack they must not mention or link anyone.
                client.send_message(channel=reply["channel"], text=escape_mrkdwn(text), thread_ts=reply.get("thread_ts"))
    except Exception:
        logger.exception("%s Could not answer the person who asked", _LOG)


def _ask(user_id: str, client: Any, channel: str, row_id: str, service: str, account: str = "", watch: str = "",
         parts: int = 0) -> None:
    """Ask once. The row is claimed first, so two runs cannot both ask; a failed post gives it back."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        # Still so: a run that ended meanwhile may have found the service again, or someone deleted the monitor.
        # The clock's time, not the transaction's: it names this asking (_asked), and two askings differ.
        cur.execute("UPDATE auto_monitors SET asked_at = clock_timestamp() WHERE id = %s AND org_id = %s AND asked_at IS NULL "
                    "AND kind = %s AND answer IS NULL AND missed >= %s RETURNING " + _asked(),
                    (row_id, org_id, _MONITOR, _MISSES_TO_ASK))
        claimed = cur.fetchone()
        if not claimed:
            return
        try:
            client.send_message(channel=channel, text=gone_text(service, account, watch, parts),
                                blocks=gone_blocks(row_id, service, account, watch, str(claimed[0]), parts))
        except Exception:
            conn.rollback()
            raise
        conn.commit()


# --- the answer ----------------------------------------------------------------------------------

def decide(user_id: str, row_id: str, delete: bool, may_answer: bool, asked: str = "") -> Tuple[str, Optional[str]]:
    """Apply Delete or Keep from the Slack question. Returns (what happened, the service).

    *asked*: the asking the pressed button belongs to (gone_blocks). An answer to an earlier asking is "back".

    "deleted", "kept", "already" (answered before), "not_allowed", "back" (the service was found
    again since the question, so there is nothing to answer), "asked_again" (found again and gone again
    since: this button is an earlier question's) or "missing" (no such monitor any more).
    The answer is claimed first, so of two presses one counts. Delete then closes the open incidents of the
    monitor and of its parts and removes them, all or nothing. Their rows become kind "gone", which holds nothing
    back: the service is watched again if it returns. A part a person deleted before stays remembered.
    """
    from routes.audit_routes import record_audit_event
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        if not org_id:
            return "missing", None
        cur.execute(
            "SELECT m.service, m.action_id, m.answer, m.missed, a.id IS NOT NULL, " + _asked("m.asked_at") + " FROM auto_monitors m "
            "LEFT JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
            "WHERE m.id = %s AND m.org_id = %s AND m.kind = %s", (row_id, org_id, _MONITOR))
        row = cur.fetchone()
    if not row or not row[4]:
        return "missing", row[0] if row else None
    service, action_id, answer, missed = row[0], str(row[1]), row[2], row[3]
    if answer:
        return "already", service
    # Keep too: it ends the question for everyone.
    if not may_answer:
        return "not_allowed", service
    # A Keep on a question that no longer stands would stop the next one from ever being asked.
    if missed < _MISSES_TO_ASK:
        return "back", service
    if asked and str(row[5]) != asked:
        return "asked_again", service
    lost = _apply(user_id, org_id, row_id, service, action_id, delete, asked)
    if lost:
        return lost, service
    if delete:
        record_audit_event(org_id, user_id, "alert_delete", "aurora", action_id,
                           {"summary": "Delete the Aurora alert '%s'" % service, "asked_by": "auto_monitors"})
    return ("deleted" if delete else "kept"), service


def _apply(user_id: str, org_id: str, row_id: str, service: str, action_id: str, delete: bool,
           asked: str = "") -> Optional[str]:
    """Claim the answer and carry it out in one transaction. Returns None, or why it did not count:
    "already" (someone answered first) or "back" (the service was found again meanwhile)."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    closed: List[str] = []
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        if delete:
            # Held first, as in deleted_by_hand: no part is saved while this goes.
            cur.execute("SELECT 1 FROM actions WHERE id = %s AND org_id = %s FOR UPDATE", (action_id, org_id))
            # One "gone" row per service: an older one gives way.
            cur.execute("DELETE FROM auto_monitors WHERE org_id = %s AND kind = %s AND lower(service) = lower(%s)",
                        (org_id, _GONE, service))
        cur.execute("UPDATE auto_monitors SET answer = %s, kind = %s, missed = 0, missed_at = NULL "
                    "WHERE id = %s AND org_id = %s AND kind = %s AND answer IS NULL AND missed >= %s "
                    "AND (%s = '' OR " + _asked() + "::text = %s)",
                    ("delete" if delete else "keep", _GONE if delete else _MONITOR, row_id, org_id, _MONITOR,
                     _MISSES_TO_ASK, asked, asked))
        if not cur.rowcount:
            cur.execute("SELECT answer FROM auto_monitors WHERE id = %s AND org_id = %s", (row_id, org_id))
            answered = cur.fetchone()
            conn.rollback()
            return "back" if answered and not answered[0] else "already"
        if delete:
            # One transaction: if closing an incident or deleting fails, the question stands and nothing changed.
            # A monitor's runs link it to its incident, so the incident is closed before the monitor goes.
            try:
                closed = _delete_with_parts(cur, org_id, user_id, action_id)
            except Exception:
                conn.rollback()
                raise
        conn.commit()
    announce_closed(user_id, org_id, closed)
    return None


def _delete_with_parts(cur, org_id: str, user_id: str, action_id: str) -> List[str]:
    """Delete this monitor and those of its parts. Returns the incidents that were closed for it."""
    from services.actions import monitor_incidents

    parts = _parts_of(cur, org_id, action_id)
    closed = [monitor_incidents.close_for_deleted(cur, org_id, user_id, each, system=action_id)
              for each in [action_id] + parts]
    _delete_monitors(cur, org_id, [action_id] + parts)
    _parts_gone(cur, org_id, parts)
    return [incident for incident in closed if incident]


def _parts_gone(cur, org_id: str, action_ids: List[str]) -> None:
    """These parts went with their system: one "gone" row per name, so an older one gives way."""
    cur.execute("DELETE FROM auto_monitors WHERE org_id = %s AND kind = %s AND lower(service) IN (SELECT lower(service) "
                "FROM auto_monitors WHERE org_id = %s AND kind = %s AND action_id::text = ANY(%s))",
                (org_id, _GONE, org_id, _MONITOR, action_ids))
    cur.execute("UPDATE auto_monitors SET kind = %s WHERE org_id = %s AND kind = %s AND action_id::text = ANY(%s)",
                (_GONE, org_id, _MONITOR, action_ids))
