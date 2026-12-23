"""Run detection checks on a schedule, with no model in the loop.

Scheduled actions (services/actions) always start an agent chat session. A check
is a saved command, so it runs here as plain code: the tick claims what is due,
one task per check executes it, and the result is folded into the check's record.

Three slower tasks keep the store honest: grading decides which fires were real
and moves checks between silent and proven, the access task says so when Aurora
can no longer run its checks, and consolidation retires what earns nothing.

A silent check's failure is a row in the database. Only a proven check's
failure opens a case.
"""

import logging
import time
from contextlib import contextmanager

from celery_config import celery_app
from services.detection import PROVIDER_LAPTOP, STATE_PROVEN, STATUS_ERROR, checks_enabled, checks_run
from services.detection import access, attention, cases, consolidation, describe, ownership, record, replay
from services.detection.assertion import Verdict
from services.detection.execution import judge
from services.detection.store import (
    REVIEW_BATCH,
    claim_due_checks,
    fires_awaiting_a_case,
    get_check_for_case,
    get_runnable_check,
    link_fire_to_case,
    orgs_review_is_due,
    put_off,
    record_result,
    reserve_case,
)
from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

# Ceiling on checks started per org per tick, so a large store that all comes
# due at once spreads over the following ticks instead of flooding the workers.
MAX_CHECKS_PER_ORG_PER_TICK = 20
# Cases retried per org per tick. The RCA path has its own rate limit; this
# only bounds how often it is asked.
MAX_CASE_RETRIES_PER_ORG_PER_TICK = 3
_LOG = "[DetectionRunner]"


def _org_representatives():
    """[(user_id, org_id)], one user per org. `users` is not RLS-protected."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT ON (org_id) id, org_id "
            "FROM users WHERE org_id IS NOT NULL "
            "ORDER BY org_id, id"
        )
        return cur.fetchall()


@contextmanager
def _org_cursor(user_id: str, org_id: str):
    """Yield (cursor, conn) scoped to *org_id*, or (None, None) when it cannot be.

    *org_id* is pinned rather than resolved from the user, so work for a check
    whose creator has left the org is still recorded.
    """
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        if set_rls_context(cur, conn, user_id, org_id=org_id, log_prefix=_LOG):
            yield cur, conn
        else:
            yield None, None


def _org_of(cur, user_id: str):
    """The org a user is in now, from the table and not the membership cache. None if gone."""
    cur.execute("SELECT org_id FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    return row[0] if row else None


def _laptop_online(user_id: str, org_id: str) -> bool:
    """Whether a laptop of this org can take a command now. False when that cannot be told."""
    try:
        from services.laptop import routing
        return routing.any_online(user_id, org_id)
    except Exception:
        logger.exception("%s Could not tell whether a laptop is online for org %s",
                         _LOG, sanitize(org_id))
        return False


def _laptop_reach(user_id: str, org_id: str):
    """Whose laptop checks can run this tick: None for anyone's, else those people's ids.

    A laptop runs commands for its owner, or for the whole org when it is
    shared. Empty when no laptop is open, and when that cannot be told.
    """
    try:
        from services.laptop import routing
        return routing.reach(user_id, org_id)
    except Exception:
        logger.exception("%s Could not tell which laptops are online for org %s",
                         _LOG, sanitize(org_id))
        return []


def _claim_limits(user_id: str, org_id: str) -> dict:
    """What claim_due_checks leaves alone this tick, so that it is not claimed.

    A laptop check has no executor while its laptop is closed. That is the
    normal state outside working hours, not a failure: running it would record
    an error on every check and tell the org Aurora had lost access.
    """
    reach = _laptop_reach(user_id, org_id)
    if reach is None:
        return {}
    if not reach:
        return {"skip_providers": (PROVIDER_LAPTOP,)}
    return {"only_creators": (PROVIDER_LAPTOP, reach)}


def _for_each_org(work, what: str) -> None:
    """Run work(cursor, conn, user_id, org_id) per org; one org failing skips only itself."""
    try:
        representatives = _org_representatives()
    except Exception:
        logger.exception("%s Failed to list orgs for %s", _LOG, what)
        return
    for user_id, org_id in representatives:
        try:
            with _org_cursor(user_id, org_id) as (cur, conn):
                if cur is not None:
                    work(cur, conn, user_id, org_id)
        except Exception:
            logger.exception("%s %s failed for org %s", _LOG, what, sanitize(org_id))


@celery_app.task(name="services.detection.runner.run_due_checks")
def run_due_checks():
    """Claim every due check and queue one run each; retry cases that did not open.

    Also asks for the title of any check that has none yet (describe.py), so
    the Monitoring page only ever reads.
    """
    if not checks_run():
        return

    claimed, awaiting, handed_over, untitled = [], [], [], []

    def _claim(cur, conn, user_id, org_id):
        # Before claiming: a check claimed under a creator who has left would
        # run, and fail, as that creator. Handed-over checks are paused, and
        # whoever installed Slack is told once, after the hand-off is committed.
        _admin, handed = ownership.reassign_orphaned_checks(cur, org_id)
        if handed:
            handed_over.append((user_id, handed))
        due = claim_due_checks(
            cur, org_id, MAX_CHECKS_PER_ORG_PER_TICK, **_claim_limits(user_id, org_id),
        )
        conn.commit()
        claimed.extend((check_id, org_id, created_by, claim) for check_id, created_by, claim in due)
        awaiting.extend(
            (fire_id, check_id, org_id, created_by, observed)
            for fire_id, check_id, observed, created_by
            in fires_awaiting_a_case(cur, org_id, MAX_CASE_RETRIES_PER_ORG_PER_TICK)
        )
        # Titles are for the legacy page: none is written where there is no such page.
        if checks_enabled() and describe.pending(cur, org_id):
            untitled.append((org_id, user_id))

    _for_each_org(_claim, "claiming due checks")

    # One small model call per org that has a new or changed check, at most
    # every describe.REQUEST_EVERY_SECONDS. An org with nothing new costs none.
    for org_id, user_id in untitled:
        describe.request(org_id, user_id)

    # After the hand-off is committed, and with no database connection held.
    for user_id, names in handed_over:
        access.message_installer(user_id, ownership.handed_over_message(names))

    for check_id, org_id, created_by, claim in claimed:
        try:
            run_check.delay(check_id, org_id, created_by, claim)
        except Exception:
            # The claim expires by itself, so the check is picked up again later.
            logger.exception("%s Failed to queue check %s", _LOG, sanitize(check_id))

    for fire_id, check_id, org_id, created_by, observed in awaiting:
        _open_or_join_case(fire_id, check_id, org_id, created_by, observed)


def _open_or_join_case(fire_id: str, check_id: str, org_id: str, user_id: str, observed: str) -> None:
    """Give a proven check's fire its case: join a fresh one on the asset, or open one."""
    try:
        with _org_cursor(user_id, org_id) as (cur, conn):
            if cur is None:
                return
            # The incident is created as *user_id*. A creator who has moved to
            # another org would carry this org's command and output with them,
            # so the case waits until the check has an owner here. Read from
            # the table, not the membership cache; open_case then has the
            # incident refused if it would land anywhere but this org.
            if _org_of(cur, user_id) != org_id:
                logger.warning("%s Check %s has no owner in its org; case not opened",
                               _LOG, sanitize(check_id))
                return
            check = get_check_for_case(cur, check_id)
            if check is None or check["state"] != STATE_PROVEN:
                return
            # Re-checked under the write: the fire may have cleared or been given
            # a case since the tick selected it, and another worker may hold it.
            reserved = reserve_case(cur, fire_id)
            cur.execute("SELECT fired_at, by_hand FROM detection_check_fires WHERE id = %s", (fire_id,))
            fired = cur.fetchone()
            existing = cases.find_open_case(cur, org_id, check["asset"]) if reserved else None
            if existing:
                link_fire_to_case(cur, fire_id, existing, opened=False)
            conn.commit()
            if not reserved or existing:
                return

        incident_id = cases.open_case(
            check, observed, user_id, org_id=org_id, fire_id=fire_id,
            fired_at=fired[0] if fired else None, by_aurora=not (fired and fired[1]),
        )
        if not incident_id:
            return
        with _org_cursor(user_id, org_id) as (cur, conn):
            if cur is None:
                return
            link_fire_to_case(cur, fire_id, incident_id, opened=True)
            conn.commit()
    except Exception:
        logger.exception("%s Failed to open a case for check %s", _LOG, sanitize(check_id))


@celery_app.task(name="services.detection.runner.run_check")
def run_check(check_id: str, org_id: str, user_id: str, claim: str | None = None, by_hand: bool = False):
    """Execute one claimed check, record the result, and open a case if it earned one.

    *by_hand*: a person asked for this run, so a case it opens is theirs, not Aurora's.
    """
    # Checked here too: runs queued before the switch was turned off must not
    # execute commands after it.
    if not checks_run():
        return
    started = time.monotonic()
    try:
        with _org_cursor(user_id, org_id) as (cur, _conn):
            check = get_runnable_check(cur, check_id) if cur is not None else None
            owner_org = _org_of(cur, check["created_by"]) if check is not None else None
        if check is None:
            return
        if check["provider"] == PROVIDER_LAPTOP and not _laptop_online(user_id, org_id):
            # The laptop closed between the claim and this run. Nothing is
            # recorded; the claim expires and the check is due again.
            return

        # The owner as of this read, from the same row as the definition: a
        # revision saved while the run was queued changes both together.
        user_id = check["created_by"]
        if owner_org != org_id:
            # Credentials and command policy are resolved from the user's
            # current org. An owner who has moved would run this org's check
            # with another org's access and write the output back here.
            # ran=False: nothing was executed, so it counts as a run that could not happen.
            verdict = Verdict(STATUS_ERROR, detail="the check's owner is no longer in this organization",
                              ran=False)
        else:
            verdict = judge(check, user_id, check_id)
        duration_ms = int((time.monotonic() - started) * 1000)

        with _org_cursor(user_id, org_id) as (cur, conn):
            if cur is None:
                return
            if verdict.deferred:
                # The laptop had no room for one more command (every overdue
                # check comes due at once when a laptop reopens). Nothing was
                # sent and nothing is recorded: the check is due again.
                put_off(cur, check_id, claim)
                conn.commit()
                return
            recorded = record_result(
                cur, check_id, org_id, verdict, duration_ms,
                revision=check["revision"], claim=claim,
            )
            if by_hand and recorded.fire_id:
                # Kept on the fire: its case may only open on a later try, by the schedule.
                cur.execute("UPDATE detection_check_fires SET by_hand = TRUE WHERE id = %s", (recorded.fire_id,))
            conn.commit()
    except Exception:
        logger.exception("%s Failed to run check %s", _LOG, sanitize(check_id))
        return

    if recorded.fire_id and recorded.state == STATE_PROVEN:
        _open_or_join_case(recorded.fire_id, check_id, org_id, user_id, verdict.observed)


@celery_app.task(name="services.detection.runner.run_due_questions")
def run_due_questions():
    """Start a look into every standing question whose time has come (questions.py).

    Also closes looks that ended without answering, and opens the incident a
    problem is still waiting for.
    """
    if not checks_run():
        return
    from services.detection import questions

    to_start, to_open = [], []

    def _collect(cur, conn, user_id, org_id):
        if questions.settle(cur, org_id):
            conn.commit()
        to_start.extend(
            (org_id, question_id, user_id)
            for question_id in questions.due(cur, org_id, questions.MAX_STARTED_PER_ORG_PER_TICK)
        )
        to_open.extend((org_id, user_id, waiting) for waiting in questions.awaiting_incident(cur, org_id))

    _for_each_org(_collect, "collecting due questions")

    # With no database connection held: each start creates a session and queues a task.
    for org_id, question_id, user_id in to_start:
        if not questions.start_run(org_id, question_id, user_id):
            logger.info("%s Question %s was not started this tick", _LOG, sanitize(question_id))
    for org_id, user_id, (question, run_id) in to_open:
        incident_id = questions.open_incident(
            question, question["created_by"], org_id, run_id,
            question.get("last_answer") or "", question.get("last_evidence") or "", "", "",
        )
        if incident_id:
            with _org_cursor(user_id, org_id) as (cur, conn):
                if cur is not None:
                    questions.set_incident(cur, question["id"], run_id, incident_id)
                    conn.commit()


@celery_app.task(name="services.detection.runner.grade_fires")
def grade_fires():
    """Decide which fires were real, and move checks between silent and proven."""
    if not checks_run():
        return

    def _grade(cur, conn, _user_id, org_id):
        hits, false_fires = record.grade_fires(cur, org_id)
        conn.commit()
        if hits or false_fires:
            logger.info("%s Graded fires for org %s: %d hit(s), %d false",
                        _LOG, sanitize(org_id), hits, false_fires)

    _for_each_org(_grade, "grading fires")


@celery_app.task(name="services.detection.runner.watch_access")
def watch_access():
    """Tell the installer, once per outage, when Aurora cannot run its checks."""
    if not checks_run():
        return

    def _watch(cur, conn, user_id, org_id):
        access.resolve_recovered(cur, org_id)
        conn.commit()
        for provider, checks, detail in access.providers_gone_blind(cur, org_id):
            # Claim first and commit: two workers must not both send the message.
            claim = access.open_alert(cur, org_id, provider, detail)
            conn.commit()
            if not claim:
                continue
            if access.tell_installer(user_id, provider, checks, detail):
                access.mark_delivered(cur, org_id, provider, claim)
            else:
                # Not delivered (no Slack, send failed): let a later pass try again.
                access.release_alert(cur, org_id, provider, claim)
            conn.commit()

    _for_each_org(_watch, "watching access")


@celery_app.task(name="services.detection.runner.consolidate_checks")
def consolidate_checks():
    """Retire duplicates, checks that were only ever wrong, and the weakest past the ceiling."""
    if not checks_run():
        return

    def _consolidate(cur, conn, _user_id, org_id):
        retired = consolidation.consolidate(cur, org_id)
        conn.commit()
        if any(retired.values()):
            logger.info("%s Consolidated org %s: %s", _LOG, sanitize(org_id), retired)

    _for_each_org(_consolidate, "consolidating checks")


@celery_app.task(name="services.detection.runner.describe_checks")
def describe_checks(org_id: str, user_id: str):
    """Give this org's checks the title, unit and priority the Monitoring page shows.

    Queued by the scheduler for an org that has a check without them
    (run_due_checks, describe.request). Not by the page: opening it only reads.
    """
    if not checks_enabled():
        return
    try:
        written = describe.describe_org(user_id, org_id)
        if written:
            logger.info("%s Described %d check(s) for org %s", _LOG, written, sanitize(org_id))
    except Exception:
        logger.exception("%s Describing checks failed for org %s", _LOG, sanitize(org_id))


@celery_app.task(name="services.detection.runner.spend_attention")
def spend_attention():
    """Post "worth a look" for long failures of unproven checks, within the weekly budget."""
    if not checks_run():
        return

    def _spend(cur, conn, user_id, org_id):
        # A run that died between claiming a post and sending it left a claim
        # with nothing behind it. Given back first, so it is a candidate again.
        if attention.release_stale_claims(cur, org_id):
            conn.commit()
        waiting = attention.candidates(cur, org_id)
        cleared = attention.cleared_to_note(cur, org_id)
        if not waiting and not cleared:
            return
        client, channel, installer = attention.slack_target(user_id)
        if client is None:
            # No Slack. The notice still goes by text when someone would get it.
            # There is no workspace clock, so it waits for a weekday daytime of
            # someone who would get it; UTC stands in for a person who saved no timezone.
            from utils.notifications.dispatcher import worth_a_look_texts_wanted
            awake = _awake(attention.working_hours_now(None, None))
            if waiting and worth_a_look_texts_wanted(org_id, awake):
                _post_worth_a_look(cur, conn, None, org_id, attention.TEXT_CHANNEL, waiting, awake)
            return
        _note_cleared(cur, conn, client, cleared)
        # A thread reply notifies nobody and went out above. A new post waits
        # for a weekday daytime; the failure is still a candidate then.
        if waiting and attention.working_hours_now(client, installer):
            _post_worth_a_look(cur, conn, client, org_id, channel, waiting, _awake(True))

    _for_each_org(_spend, "spending attention")


def _awake(organization_daytime: bool):
    """The quiet-hours rule for a Dynamic alerting text: weekday daytime on the person's own clock.

    Returns a function of a person's timezone. Someone who saved no timezone
    follows *organization_daytime*, the clock the notice itself went by.
    """
    def awake(timezone_name) -> bool:
        own = attention.daytime_in(timezone_name)
        return organization_daytime if own is None else own
    return awake


def _note_cleared(cur, conn, client, cleared) -> None:
    """Reply in the thread of each post whose failure has since cleared."""
    for fire_id, posted_channel, ts, hours in cleared:
        # Marked first, so a crash after sending cannot say it twice.
        noted = attention.mark_clear_noted(cur, fire_id)
        conn.commit()
        if not noted:
            continue
        _sent, refused = _send(client, posted_channel, attention.cleared_message(hours), thread_ts=ts)
        if refused:
            attention.unmark_clear_noted(cur, fire_id)
            conn.commit()


def _post_worth_a_look(cur, conn, client, org_id: str, channel: str, waiting, awake=None) -> None:
    """Tell people about the strongest waiting failures, as far as the budget goes.

    Slack and text are two channels for the same notice and neither waits on
    the other: an organization without Slack (*client* is None, and the budget
    is kept under attention.TEXT_CHANNEL) still gets the text, and a post Slack
    refuses does not stop it. *awake* keeps the text to the people for whom it
    is a weekday daytime (see _awake).
    """
    from utils.notifications.dispatcher import notify_worth_a_look

    budget, spent = attention.channel_budget(cur, org_id, channel)
    for candidate in waiting[:max(0, budget - spent)]:
        # Claimed and committed before sending: two workers must not both post.
        # The claim re-reads the budget under a lock; the slice above only
        # avoids asking for more than could possibly be granted.
        claimed = attention.claim(cur, org_id, candidate["fire_id"], channel)
        conn.commit()
        if not claimed:
            continue
        ts, refused = None, True
        if client is not None:
            ts, refused = _send(
                client, channel, attention.worth_a_look_message(candidate, budget),
                blocks=attention.worth_a_look_blocks(candidate, budget),
            )
        # Between the two commits, so a slow text holds no transaction open.
        texted = notify_worth_a_look(org_id, candidate, awake)
        if ts:
            attention.record_post(cur, candidate["fire_id"], ts)
        elif refused and not texted:
            attention.release(cur, candidate["fire_id"])
        else:
            # It went out by text alone, or Slack's answer is unknown and it may
            # be in the channel. Kept, and marked so the stale-claim sweep does
            # not hand it out a second time. There is no post to reply under.
            attention.record_post(cur, candidate["fire_id"], attention.TS_UNKNOWN)
        conn.commit()


def _send(client, channel: str, text: str, thread_ts: str | None = None,
          blocks: list | None = None) -> tuple[str | None, bool]:
    """Post to Slack. Returns (message ts, whether Slack refused it).

    Three outcomes, and they are not the same:
    - (ts, False): posted.
    - (None, True): Slack answered and said no. Nothing was posted, so the
      caller may give the post back to be tried again.
    - (None, False): the request failed in transit. Slack may have accepted it
      before the connection dropped, so the caller must not try again: a second
      attempt could post the same thing twice. One possibly-missing post was
      judged better than a possible duplicate in a tier that promises to be quiet.
    """
    from connectors.slack_connector.client import SlackAPIError

    try:
        result = client.send_message(channel=channel, text=text, thread_ts=thread_ts, blocks=blocks)
    except SlackAPIError:
        logger.warning("%s Slack refused a post", _LOG, exc_info=True)
        return None, True
    except Exception:
        logger.exception("%s Slack post failed in transit", _LOG)
        return None, False
    ts = (result or {}).get("ts")
    return (ts, False) if ts else (None, True)


@celery_app.task(name="services.detection.runner.run_fire_drills")
def run_fire_drills():
    """Queue one drill per proven check that was admitted by a replay.

    One task per check, on the checks' own queue: a drill runs a command
    against a customer's system and can take as long as the command timeout,
    so a few hundred of them in one task would not finish.
    """
    if not checks_run():
        return

    targets = []

    def _collect(cur, _conn, _user_id, org_id):
        targets.extend((org_id, target["created_by"], str(target["id"]))
                       for target in replay.drill_targets(cur, org_id))

    _for_each_org(_collect, "collecting fire drills")

    for org_id, owner, check_id in targets:
        try:
            run_fire_drill.delay(check_id, org_id, owner)
        except Exception:
            logger.exception("%s Failed to queue a fire drill for check %s", _LOG, sanitize(check_id))


@celery_app.task(name="services.detection.runner.run_fire_drill")
def run_fire_drill(check_id: str, org_id: str, user_id: str):
    """Re-run the replay that admitted one proven check; demote it if it now misses.

    A check can stop catching its own incident without anyone revising it: a
    log format changes, a metric is renamed. The replay that let it in is the
    test that says so. A demoted check is put up for review, so the agent
    looks at why.
    """
    if not checks_run():
        return
    try:
        with _org_cursor(user_id, org_id) as (cur, _conn):
            # Read again here: it may have been revised, demoted or retired
            # since it was queued.
            found = replay.drill_targets(cur, org_id, check_id) if cur is not None else []
            owner_org = _org_of(cur, found[0]["created_by"]) if found else None
        if not found:
            return
        target = found[0]
        if owner_org != org_id:
            # Same rule as a scheduled run: the replay executes with the
            # owner's access, and an owner who has moved has another org's.
            return
        if replay.still_catches(target) is not False:
            return
        with _org_cursor(user_id, org_id) as (cur, conn):
            if cur is None:
                return
            replay.fail_drill(
                cur, check_id, org_id, target["revision"],
                "Fire drill: replayed over incident %s, this check no longer fails."
                % target["replay"].get("incident_id"),
            )
            conn.commit()
        logger.info("%s Fire drill demoted check %s", _LOG, sanitize(check_id))
    except Exception:
        logger.exception("%s Fire drill failed for check %s", _LOG, sanitize(check_id))


@celery_app.task(name="services.detection.runner.review_checks")
def review_checks():
    """Hand checks that stopped working to the agent, for orgs that have any.

    The work is the built-in "Check Review" action, so it shows up with the
    other actions, its instructions can be edited and it can be turned off. It
    is started from here rather than on a schedule so an org with nothing to
    review costs no model call.
    """
    if not checks_enabled():
        return
    from services.actions.check_review_action import SYSTEM_KEY

    waiting = []

    def _find(cur, _conn, _user_id, org_id):
        if not orgs_review_is_due(cur, org_id):
            return
        cur.execute(
            """SELECT a.id, a.created_by FROM actions a
               WHERE a.org_id = %s AND a.system_key = %s AND a.enabled
                 AND NOT EXISTS (SELECT 1 FROM action_runs r WHERE r.action_id = a.id
                                 AND r.status IN ('pending', 'running'))""",
            (org_id, SYSTEM_KEY),
        )
        row = cur.fetchone()
        if row:
            waiting.append((str(row[0]), row[1], org_id))

    _for_each_org(_find, "finding checks to review")

    from services.actions.executor import dispatch_action

    for action_id, owner, org_id in waiting:
        try:
            with _org_cursor(owner, org_id) as (cur, conn):
                if cur is None:
                    continue
                # Two overlapping passes would both see no active run and both
                # start one. The lock is held until this pass has created its
                # run, and the second pass then finds it.
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("detection-review:%s" % action_id,))
                cur.execute(
                    "SELECT 1 FROM action_runs WHERE action_id = %s AND status IN ('pending', 'running')",
                    (action_id,),
                )
                if cur.fetchone() is None:
                    dispatch_action(action_id=action_id, user_id=owner,
                                    trigger_context={"source": "detection_review", "batch": REVIEW_BATCH})
                conn.commit()
        except Exception:
            logger.exception("%s Could not start the check review for org %s", _LOG, sanitize(org_id))
