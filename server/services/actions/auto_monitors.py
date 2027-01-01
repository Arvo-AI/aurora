"""Automatic monitors: after discovery, Aurora makes the monitors a company is missing.

Discovery maps what is running. A second run (``run_auto_monitors`` in
chat/background/prediscovery_task.py) then compares the map with the monitors and
alerts that exist, and makes a monitor for each system nothing watches, with
``manage_alert(op='create')``: the row the Monitoring page writes. The study, the
checks and the incidents follow from that row as for any monitor.

``auto_monitors`` keeps what these runs made, for which service and why. A row
outlives its monitor, so one a person deleted is not made again. It also counts the
runs in a row that did not find the service any more (``missed``): at two, the
incidents channel is asked once whether to delete the monitor. A monitor deleted
that way is kept as kind ``gone``: if the service comes back, it is watched again.

The run only makes monitors. It never changes, mutes or deletes one: the tool
refuses, and a delete happens only when a person presses Delete in Slack.

``AUTO_MONITORS_ENABLED`` is the switch for the whole install, off by default.
"""
import logging
import os
import re
import threading
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple

from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[AutoMonitors]"
# Not "prediscovery": discovery finds its own last run, and its page its status, by that source.
SOURCE = "auto_monitors"
ASKED, AFTER_DISCOVERY = "asked", "discovery"
REPORT_TOOL = "report_services"
# Each new monitor starts with a study on the main model.
MAX_NEW_PER_RUN = 10
# Covers the post after a run and the question about a service that is gone. On by default.
PREFERENCE = "slack_auto_monitor_notifications"
ACTION_DELETE, ACTION_KEEP = "auto_monitor_delete", "auto_monitor_keep"
_MISSES_TO_ASK = 2
# Two misses are two daily discoveries only when they are this far apart: a run somebody
# starts by hand an hour after the nightly one is not a second day.
_HOURS_APART = 20
# And "two days in a row" only when the earlier one is this recent: an older miss is forgotten.
_MISS_KEPT_HOURS = 72
# A run that ended as it should: it reported, and its chat did not fail (the run row's answer).
_REPORTED, _ENDED_OK = "reported", "ok"
_TEXT_CHARS = 1500
# A running run's hold on its org: renewed every beat, gone this long after its worker died.
_HOLD_SECONDS, _HOLD_BEAT_SECONDS = 150, 30
# Celery's queue for what a person waits on (celery_config.py): workers take it before the default one.
_WAITED_ON_QUEUE = "high"
_IDLE_KEPT = 50
_WHY_CHARS = 300
_IDLE_WHY_CHARS = 90
_MONITOR, _IDLE, _UNREADABLE, _GONE, _RUN = "monitor", "idle", "unreadable", "gone", "run"


def enabled() -> bool:
    from services.actions.monitor_verdict import monitors_are_actions

    return (os.getenv("AUTO_MONITORS_ENABLED") or "").strip().lower() == "true" and monitors_are_actions()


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
  this one, in the account shown. `deleted` names the ones a person deleted: never make one of
  them again, under any name.

An alert covers a failure only if it can actually fire: it is not muted or disabled, it
watches a metric or log that still exists, and it notifies someone. A muted, broken or
unrouted alert is a blind spot. Compare what each one watches, not only its name: an alarm
named after a service may watch something else, and one with another name may cover it.

## STEP 3: CLOSE THE GAPS
For each system nothing watches, call manage_alert(op='create') once: one monitor per system (a
service with its database and queue), never one per kind of failure. Aurora studies it and
writes the checks itself.
- asset: the bare service name exactly as incidents name it.
- watch: one plain sentence saying what must keep working for the people who use it, such as
  "Customers must be able to complete a checkout."
- account: the cloud account, project, subscription or cluster it runs in, by its id.
- why: one short plain sentence for the teammates who will read it in Slack: what the system
  is, and what of it nothing watched. At most 25 words. Only what the watch sentence covers.
  No commands, counts, ids or timestamps.
Skip a system that did no real work in the last 7 days (no requests, no jobs run, nothing
written): it is idle. Check this in its metrics or logs, do not assume it.
Never make a monitor in an account or cluster you could not read in this run (an agent that
is offline, access denied): it could not be checked. Report it as unreadable instead.
Make at most %(max_new)d in this run: what customers use first (and the data stores under it), then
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
- unreadable: each account or cluster you could not read in this run: its id alone, written as
  manage_alert listed it when it did, with no reason. A service there is not gone: Aurora lost access.

## RULES
- The local filesystem is Aurora's own code: never use terminal_exec to read local files.
- Never run a command that changes anything. Never open PRs. Write no memory.
- Only describe infrastructure you actually found. If nothing is connected that you can read,
  call %(report)s with empty lists and stop.""" % {"max_new": MAX_NEW_PER_RUN, "report": REPORT_TOOL}


# --- what the run's tools write. *cur* has the org set for row security. -------------------------

def known(cur, org_id: str) -> Tuple[Dict[str, Dict[str, str]], List[str]]:
    """({monitor id: {account, why}} for the monitors these runs made, [services whose monitor a person deleted])."""
    cur.execute(
        "SELECT m.service, m.account, a.id, m.why FROM auto_monitors m "
        "LEFT JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
        "WHERE m.org_id = %s AND m.kind = %s ORDER BY m.service", (org_id, _MONITOR))
    rows = cur.fetchall()
    return ({str(r[2]): {"account": r[1] or "", "why": r[3] or ""} for r in rows if r[2]},
            [r[0] for r in rows if not r[2]])


def last_run(cur, org_id: str) -> Optional[Dict[str, str]]:
    """How the latest run of this org stands, for a chat that is asked about it: the model does not
    see the result that run added to the conversation. None when there was none."""
    # Which chat is a run is read from this table, which only the server writes: a chat's owner can
    # write anything into its ui_state.
    cur.execute(
        "SELECT m.session_id, s.status, s.updated_at, m.answer FROM auto_monitors m "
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
            "result": result_text(made, idle, unreadable, row[3] == _ENDED_OK)}


def _sorted(rows) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]], List[str]]:
    """(made, idle, unreadable) from one run's rows of (kind, service, why)."""
    return ([(r[1], r[2] or "") for r in rows if r[0] == _MONITOR], [(r[1], r[2] or "") for r in rows if r[0] == _IDLE],
            [r[1] for r in rows if r[0] == _UNREADABLE])


def refusal(cur, org_id: str, session_id: str, service: str) -> Optional[str]:
    """Why this run may not make a monitor on *service*, or None. Called under the org's make-monitor lock."""
    cur.execute("SELECT 1 FROM auto_monitors WHERE org_id = %s AND kind = %s AND lower(service) = lower(%s)",
                (org_id, _MONITOR, service))
    if cur.fetchone():
        return "Aurora made a monitor on this before, and a person deleted or kept it. It is not made again."
    cur.execute("SELECT COUNT(*) FROM auto_monitors WHERE org_id = %s AND kind = %s AND session_id = %s",
                (org_id, _MONITOR, session_id))
    if cur.fetchone()[0] >= MAX_NEW_PER_RUN:
        return "This run has made its %d monitors. The rest wait for the next run." % MAX_NEW_PER_RUN
    return None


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


def report(cur, org_id: str, session_id: str, idle: List[Dict[str, Any]], gone: List[str],
           unreadable: List[str], seen: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """Keep what the run skipped as idle, and count a miss for each monitor whose service is gone.

    A miss count is cleared only for a service the run says it saw: a run that read nothing, or
    did not look, says nothing about it.
    """
    cur.execute("UPDATE auto_monitors SET answer = %s WHERE org_id = %s AND kind = %s AND session_id = %s AND answer IS NULL",
                (_REPORTED, org_id, _RUN, session_id))
    cur.execute("DELETE FROM auto_monitors WHERE org_id = %s AND kind IN (%s, %s)", (org_id, _IDLE, _UNREADABLE))
    kept = _keep_idle(cur, org_id, session_id, idle)
    missing = {_line(name, 255).lower() for name in gone}
    found = {_line(name, 255).lower() for name in seen} - missing
    # By whole words: account "1" is not in "cluster-10".
    unread = {_words(_line(name, 255)) for name in unreadable}
    # Kept so that the people who read the post know what was not looked at.
    for name in sorted({_line(name, _IDLE_WHY_CHARS) for name in unreadable} - {""})[:_IDLE_KEPT]:
        cur.execute("INSERT INTO auto_monitors (org_id, kind, service, session_id) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING", (org_id, _UNREADABLE, name, session_id))
    cur.execute(
        "SELECT m.id, m.service, m.account, a.name FROM auto_monitors m JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
        "WHERE m.org_id = %s AND m.kind = %s AND m.answer IS NULL", (org_id, _MONITOR))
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
                "UPDATE auto_monitors SET missed_at = NOW(), missed = CASE WHEN missed_at < NOW() - %s * INTERVAL '1 hour' "
                "THEN 1 ELSE missed + 1 END WHERE id = %s AND org_id = %s "
                "AND (missed_at IS NULL OR missed_at < NOW() - %s * INTERVAL '1 hour')",
                (_MISS_KEPT_HOURS, row_id, org_id, _HOURS_APART))
            counted += cur.rowcount
        elif names & found:
            # Found again: a question still open is void (decide refuses its Delete), and it may be asked anew.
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


STARTED, OFF, RUNNING, NO_OWNER = "started", "off", "running", "no_owner"


def start(user_id: str, asked: bool = False, reply: Optional[Dict[str, Any]] = None) -> str:
    """Start the run for this user's org: STARTED, or OFF, RUNNING (one is going) or NO_OWNER (no admin can own monitors).

    *asked*: a person asked for it, and discovery did not just finish. Either way the run is Aurora's
    own (neither trigger is a person's in utils/run_identity.py): it runs as an admin the asker may
    not be, so it gets Aurora's connector access and not that admin's.
    *reply*: where that person asked (user_id, session_id, source and the source's own address), so
    that the result goes back there.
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
    # One run per org: two would each make their ten. This hold covers the wait in the queue; held() takes over.
    if redis is not None and not redis.set(_lock_key(org_id), "1", nx=True, ex=investigation_timeout_seconds() + 60):
        return RUNNING
    try:
        from chat.background.prediscovery_task import run_auto_monitors

        # Someone who asked is waiting for the answer: their run does not queue behind hours of
        # background jobs (a Slack description backfill holds hundreds). Discovery's own run can wait.
        run_auto_monitors.apply_async(
            kwargs={"user_id": runs_as, "trigger": ASKED if asked else AFTER_DISCOVERY, "reply": reply,
                    "org_id": org_id},
            **({"queue": _WAITED_ON_QUEUE} if asked else {}))
    except Exception:
        finished(org_id)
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


def _hold(org_id: Optional[str]) -> None:
    from utils.cache.redis_client import get_redis_client

    try:
        redis = get_redis_client()
        if redis is not None and org_id:
            redis.set(_lock_key(org_id), "1", ex=_HOLD_SECONDS)
    except Exception:
        logger.exception("%s Could not renew the run of org %s", _LOG, sanitize(org_id))


@contextmanager
def held(org_id: Optional[str]):
    """Hold the org for as long as the run goes, and no longer.

    start() holds it for the wait in the queue. From here a beat renews a short hold, so a run
    whose worker died frees the org within minutes: the next ask starts a run and is not told for
    an hour that one is going.
    """
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(_HOLD_BEAT_SECONDS):
            _hold(org_id)
            if stop.is_set():
                # The run ended while this beat was in Redis: its hold must not outlive the run.
                finished(org_id)

    _hold(org_id)
    thread = threading.Thread(target=beat, name="auto-monitors-hold", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)


def finished(org_id: Optional[str]) -> None:
    """The run is over, however it ended: the next one may start."""
    from utils.cache.redis_client import get_redis_client

    try:
        redis = get_redis_client()
        if redis is not None and org_id:
            redis.delete(_lock_key(org_id))
    except Exception:
        logger.exception("%s Could not free the run of org %s", _LOG, sanitize(org_id))


# --- Slack, by code ------------------------------------------------------------------------------

def _page(label: str) -> str:
    base = (os.getenv("FRONTEND_URL") or "").strip().rstrip("/")
    return "<%s/checks|%s>" % (base, label) if base else ""


def _count(number: int) -> str:
    return "a monitor" if number == 1 else "%d monitors" % number


def made_text(made: List[Tuple[str, str]], idle: List[Tuple[str, str]], unreadable: Optional[List[str]] = None,
              asker: str = "") -> str:
    """The post after a run: what was made and why, what was left alone, and how to undo it."""
    from utils.notifications.slack_threading import escape_mrkdwn

    count = len(made)
    lead = ("%s asked Aurora to watch what nothing was watching. It" % escape_mrkdwn(asker) if asker
            else "After today's discovery, Aurora")
    lines = ["%s set up %s for %s nothing was watching:" % (lead, _count(count), "a service" if count == 1 else "services")]
    lines += ["• *%s*%s" % (escape_mrkdwn(service), ": " + escape_mrkdwn(why) if why else "") for service, why in made]
    if count >= MAX_NEW_PER_RUN:
        lines.append("It sets up %d at most in one go. The next discovery goes on from here." % MAX_NEW_PER_RUN)
    if idle:
        lines.append("Left alone, no activity in 7 days: %s. To watch one anyway, tell Aurora to watch it by name." % "; ".join(
            escape_mrkdwn(name) + (" (%s)" % escape_mrkdwn(_line(why, _IDLE_WHY_CHARS)) if why else "") for name, why in idle))
    if unreadable:
        lines.append("Could not check: %s." % ", ".join(escape_mrkdwn(name) for name in unreadable))
    page = _page("the Monitoring page")
    lines.append("Don't want one? Delete it on %s and Aurora will not make it again." % (page or "the Monitoring page"))
    return "\n".join(lines)


def result_text(made: List[Tuple[str, str]], idle: List[Tuple[str, str]], unreadable: List[str], finished_ok: bool) -> str:
    """The same, in plain words, for the person who asked: it goes to their chat, or to their phone."""
    if made:
        said = "I set up %s: %s. %s on the Monitoring page." % (
            _count(len(made)), ", ".join(name for name, _ in made), "It is" if len(made) == 1 else "They are")
        if len(made) >= MAX_NEW_PER_RUN:
            said += " That is the most I set up in one go: ask again for the rest."
    elif finished_ok:
        said = "I looked at what is connected and found nothing that needs a new monitor."
    else:
        return "I could not finish looking for what nothing watches, and set up no monitor. Ask me again to retry."
    if not finished_ok:
        said += " I could not finish, so there may be more: ask me again to go on."
    if idle:
        said += " Left alone, no activity in 7 days: %s." % ", ".join(name for name, _ in idle)
    if unreadable:
        said += " Could not check: %s." % ", ".join(unreadable)
    return said


def gone_text(service: str, account: str = "", watch: str = "") -> str:
    from utils.notifications.slack_threading import escape_mrkdwn

    where = " in %s" % escape_mrkdwn(account) if account else ""
    watches = "\nIts monitor watches: %s" % escape_mrkdwn(_line(watch, 200)) if watch else ""
    return ("*%s*%s seems to be gone: Aurora has not found it on two days in a row.%s\nDelete the monitor? Delete also "
            "closes the incident it has open, unless another alert is attached to that one. Keep leaves it running, and Aurora will not ask again."
            % (escape_mrkdwn(service), where, watches))


def gone_blocks(row_id: str, service: str, account: str = "", watch: str = "") -> List[Dict[str, Any]]:
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": gone_text(service, account, watch)}},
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


def will_post(user_id: str) -> bool:
    """Whether a run's result reaches Slack: the setting is on and there is an incidents channel."""
    from utils.auth.stateless_auth import get_org_id_for_user

    return _channel(user_id, get_org_id_for_user(user_id))[1] is not None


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


def _read_run(user_id: str, session_id: str) -> Optional[Tuple[str, list, list]]:
    """(org, the run's rows, the monitors to ask about), or None when it could not be read."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
            if not org_id:
                return None
            cur.execute("SELECT kind, service, why FROM auto_monitors WHERE org_id = %s AND session_id = %s "
                        "ORDER BY created_at, service", (org_id, session_id))
            rows = cur.fetchall()
            cur.execute(
                "SELECT m.id, m.service, m.account, a.instructions FROM auto_monitors m "
                "JOIN actions a ON a.id = m.action_id AND a.org_id = m.org_id "
                "WHERE m.org_id = %s AND m.kind = %s AND m.missed >= %s AND m.asked_at IS NULL AND m.answer IS NULL "
                "ORDER BY m.service", (org_id, _MONITOR, _MISSES_TO_ASK))
            return org_id, rows, [(str(r[0]), r[1], r[2] or "", r[3] or "") for r in cur.fetchall()]
    except Exception:
        logger.exception("%s Could not read what run %s made", _LOG, sanitize(session_id))
        return None


def after_run(user_id: str, session_id: str, reply: Optional[Dict[str, Any]] = None, finished_ok: bool = True) -> None:
    """Tell the incidents channel what the run made, ask about services that are gone, and answer whoever asked. Never raises."""
    read = _read_run(user_id, session_id)
    if not read:
        if reply:
            _answer(reply, result_text([], [], [], False))
        return
    org_id, rows, gone = read
    made, idle, unreadable = _sorted(rows)
    if reply:
        _answer(reply, result_text(made, idle, unreadable, finished_ok))
    if not made and not gone:
        return
    client, channel = _channel(user_id, org_id)
    if not channel:
        return
    if made:
        try:
            client.send_message(channel=channel, text=made_text(made, idle, unreadable, person_name((reply or {}).get("user_id") or "")))
        except Exception:
            logger.exception("%s Could not post what run %s made", _LOG, sanitize(session_id))
    for row_id, service, account, watch in gone:
        try:
            _ask(user_id, client, channel, row_id, service, account, watch)
        except Exception:
            logger.exception("%s Could not ask about a service that is gone (%s)", _LOG, sanitize(row_id))


def after_run_not_started(reply: Dict[str, Any]) -> None:
    """The run ended before it began (it was switched off meanwhile, or blocked): the person who asked still hears."""
    _answer(reply, result_text([], [], [], False))


def _answer(reply: Dict[str, Any], text: str) -> None:
    """Give the person who asked the result where they asked: in their chat, and by text or in their Slack thread."""
    try:
        from chat.background.task import _append_block_message

        from utils.auth.stateless_auth import get_org_id_for_user

        asker, session = str(reply.get("user_id") or ""), str(reply.get("session_id") or "")
        # The run took a while: someone who left the organization meanwhile is told nothing about it.
        if not asker or not reply.get("org_id") or get_org_id_for_user(asker) != reply["org_id"]:
            return
        if session:
            _append_block_message(session, asker, text)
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


def _ask(user_id: str, client: Any, channel: str, row_id: str, service: str, account: str = "", watch: str = "") -> None:
    """Ask once. The row is claimed first, so two runs cannot both ask; a failed post gives it back."""
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        cur.execute("UPDATE auto_monitors SET asked_at = NOW() WHERE id = %s AND org_id = %s AND asked_at IS NULL",
                    (row_id, org_id))
        if not cur.rowcount:
            return
        try:
            client.send_message(channel=channel, text=gone_text(service, account, watch),
                                blocks=gone_blocks(row_id, service, account, watch))
        except Exception:
            conn.rollback()
            raise
        conn.commit()


# --- the answer ----------------------------------------------------------------------------------

def decide(user_id: str, row_id: str, delete: bool, may_answer: bool) -> Tuple[str, Optional[str]]:
    """Apply Delete or Keep from the Slack question. Returns (what happened, the service).

    "deleted", "kept", "already" (answered before), "not_allowed", "back" (Delete, but the service
    was found again since the question) or "missing" (no such monitor any more).
    The answer is claimed first, so of two presses one counts. Delete then closes the monitor's
    open incident and removes the monitor, all or nothing. Its row becomes kind "gone", which holds nothing back:
    the service is watched again if it returns.
    """
    from routes.audit_routes import record_audit_event
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org_id = set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        if not org_id:
            return "missing", None
        cur.execute(
            "SELECT m.service, m.action_id, m.answer, m.missed, a.id IS NOT NULL FROM auto_monitors m "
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
    if delete and missed < _MISSES_TO_ASK:
        return "back", service
    lost = _apply(user_id, org_id, row_id, service, action_id, delete)
    if lost:
        return lost, service
    if delete:
        record_audit_event(org_id, user_id, "alert_delete", "aurora", action_id,
                           {"summary": "Delete the Aurora alert '%s'" % service, "asked_by": "auto_monitors"})
    return ("deleted" if delete else "kept"), service


def _apply(user_id: str, org_id: str, row_id: str, service: str, action_id: str, delete: bool) -> Optional[str]:
    """Claim the answer and carry it out in one transaction. Returns None, or why it did not count:
    "already" (someone answered first) or "back" (a Delete met a service found again meanwhile)."""
    from services.actions import monitor_incidents
    from utils.auth.stateless_auth import set_rls_context
    from utils.db.connection_pool import db_pool

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, user_id, log_prefix=_LOG)
        if delete:
            # One "gone" row per service: an older one gives way.
            cur.execute("DELETE FROM auto_monitors WHERE org_id = %s AND kind = %s AND lower(service) = lower(%s)",
                        (org_id, _GONE, service))
        cur.execute("UPDATE auto_monitors SET answer = %s, kind = %s, missed = 0, missed_at = NULL "
                    "WHERE id = %s AND org_id = %s AND kind = %s AND answer IS NULL AND missed >= %s",
                    ("delete" if delete else "keep", _GONE if delete else _MONITOR, row_id, org_id, _MONITOR,
                     _MISSES_TO_ASK if delete else 0))
        if not cur.rowcount:
            cur.execute("SELECT answer FROM auto_monitors WHERE id = %s AND org_id = %s", (row_id, org_id))
            answered = cur.fetchone()
            conn.rollback()
            return "back" if delete and answered and not answered[0] else "already"
        if delete:
            # The claim is not yet committed: if closing the incident or deleting fails, the question stands.
            # The monitor's runs link it to its incident, so the incident is closed before the monitor goes.
            try:
                monitor_incidents.close_for_deleted(user_id, action_id)
                cur.execute("DELETE FROM actions WHERE id = %s AND org_id = %s AND trigger_config->>'monitor' = 'true'",
                            (action_id, org_id))
            except Exception:
                conn.rollback()
                raise
        conn.commit()
    return None
