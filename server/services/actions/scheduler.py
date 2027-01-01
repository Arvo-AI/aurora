"""Periodic task to dispatch scheduled actions."""
import hashlib
import logging
from datetime import datetime, timedelta, timezone

from celery_config import celery_app
from services.actions.monitor_verdict import MUTED_UNTIL, muted_until
from services.actions.ownership import reassign_actions_to_admin
from services.actions.schedule import stored_interval
from services.detection import MONITORING_ACTIONS, MONITORING_LEGACY, monitoring_version
from utils.db.connection_pool import db_pool
from utils.auth.stateless_auth import set_rls_context
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_LOG = "[ActionScheduler]"

_ACTIONS_QUERY = """
    SELECT a.id, a.org_id, a.created_by, a.system_key,
           a.trigger_config->>'interval_seconds' AS interval_seconds,
           MAX(r.started_at) AS last_run_at, a.is_system, a.created_at,
           COALESCE(a.trigger_config->>'monitor', '') = 'true' AS marked_monitor,
           a.trigger_config->>'muted_until' AS muted_until,
           EXISTS (SELECT 1 FROM auto_monitors m WHERE m.action_id = a.id AND m.org_id = a.org_id
                   AND m.kind = 'monitor' AND m.parent_id IS NOT NULL) AS is_part
    FROM actions a
    LEFT JOIN action_runs r ON r.action_id = a.id
    WHERE a.trigger_type = 'on_schedule' AND a.enabled = true
      AND a.org_id = %s
      AND NOT EXISTS (
        SELECT 1 FROM action_runs ar
        WHERE ar.action_id = a.id AND ar.status IN ('pending', 'running')
      )
    GROUP BY a.id
"""


_FIRST_ADMIN_SQL = "SELECT id FROM users WHERE org_id = %s AND role = %s ORDER BY created_at LIMIT 1"
_BACKFILL_LOCK = "system-actions-backfill"


def _seed_missing_system_actions(cur, org_id: str, fallback_user_id: str) -> int:
    """Give the org any built-in action it doesn't have yet. Returns how many were added.

    One query when nothing is missing; seeding runs only when a key is.
    """
    from services.actions.system_actions import SYSTEM_ACTIONS, seed_system_actions
    from utils.auth import ROLE_ADMIN

    cur.execute(
        "SELECT system_key FROM actions WHERE org_id = %s AND system_key IS NOT NULL",
        (org_id,),
    )
    have = {row[0] for row in cur.fetchall()}
    if all(action["system_key"] in have for action in SYSTEM_ACTIONS):
        return 0
    # Owned by an admin: scheduled runs execute as the owner, and an action
    # that writes (checks, PRs) needs someone allowed to.
    cur.execute(_FIRST_ADMIN_SQL, (org_id, ROLE_ADMIN))
    admin = cur.fetchone()
    return seed_system_actions(org_id, str(admin[0]) if admin else fallback_user_id)


@celery_app.task(name="services.actions.scheduler.backfill_system_actions")
def backfill_system_actions() -> int:
    """Celery entry point for backfill_missing_system_actions."""
    return backfill_missing_system_actions()


def backfill_missing_system_actions() -> int:
    """Give every existing org the built-in actions it is missing. Returns orgs changed.

    Built-ins are rows per org. New orgs get them when they are created; this
    covers orgs that existed before a release added a built-in. It is enqueued
    once per server start (after the schema migration), not on a schedule.

    Seeding only inserts rows. What starts work is the scheduler, and a
    built-in that has never run first runs at a point spread across its
    interval (_first_run_at), so seeding every org at once does not start the
    same run everywhere in the same minute.
    """
    import time

    changed = 0
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        # Several pods start together; one backfill is enough.
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (_BACKFILL_LOCK,))
        if not cur.fetchone()[0]:
            return 0
        try:
            cur.execute(
                "SELECT DISTINCT ON (org_id) id, org_id FROM users "
                "WHERE org_id IS NOT NULL ORDER BY org_id, id"
            )
            for user_id, org_id in cur.fetchall():
                try:
                    if not set_rls_context(cur, conn, user_id, log_prefix=_LOG):
                        continue
                    if _seed_missing_system_actions(cur, org_id, user_id):
                        changed += 1
                    conn.commit()
                except Exception:
                    logger.exception("%s Backfill failed for org %s", _LOG, sanitize(org_id))
                    conn.rollback()
                # Gentle on the database: a few hundred small transactions, paced.
                time.sleep(0.05)
        finally:
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (_BACKFILL_LOCK,))
            conn.commit()
    if changed:
        logger.info("%s Seeded missing built-in actions for %d org(s)", _LOG, changed)
    return changed


def _first_run_at(action_id, created_at, interval_seconds):
    """When a built-in action, or the monitor of a system's part, that has never run is first due.

    Built-ins are seeded into every org at once (a new release adds one to all
    of them within a minute), and an action with no run would otherwise be due
    immediately: every org would start the same agent run in the same minute.
    Each one instead first runs at a fixed point inside its interval, derived
    from its id, so the first runs spread evenly over the interval.
    """
    digest = hashlib.sha256(str(action_id).encode()).digest()
    offset = int.from_bytes(digest[:8], "big") % max(int(interval_seconds), 1)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return created_at + timedelta(seconds=offset)


def _is_due(interval_seconds, last_run_at, now):
    """Return True if the action should be dispatched based on its interval."""
    if not interval_seconds or interval_seconds < 300:
        return False
    if not last_run_at:
        return True
    if last_run_at.tzinfo is None:
        last_run_at = last_run_at.replace(tzinfo=timezone.utc)
    return (now - last_run_at).total_seconds() >= interval_seconds


def _mute_ended(mute_end, last_run_at, now) -> bool:
    """Whether a monitor's mute ended since its last run: it looks again at once, not a day later."""
    end = muted_until({MUTED_UNTIL: mute_end})
    if end is None or last_run_at is None:
        return False
    if last_run_at.tzinfo is None:
        last_run_at = last_run_at.replace(tzinfo=timezone.utc)
    return last_run_at < end <= now


def _version_runs(version: str, system_key, marked_monitor) -> bool:
    """Whether this install's Monitoring (MONITORING_VERSION) lets a scheduled Action run.

    A monitor runs only where monitors are Actions. A built-in that belongs to
    legacy Monitoring runs only on legacy: on any other version its tools are
    withheld, so a run could not do what its instructions say. Everything else
    always runs.
    """
    from services.actions.system_actions import LEGACY_MONITORING_KEYS

    if marked_monitor:
        return version == MONITORING_ACTIONS
    return version == MONITORING_LEGACY or system_key not in LEGACY_MONITORING_KEYS


def _has_room(user_id) -> bool:
    """Whether this user is under the background-chat cap. Asking takes no slot."""
    from chat.background.task import has_background_chat_room
    return has_background_chat_room(user_id)


@celery_app.task(name="services.actions.scheduler.run_scheduled_actions")
def run_scheduled_actions():
    """Check all on_schedule actions and dispatch any that are due.

    The actions and action_runs tables are RLS-protected, so we iterate
    per-org to satisfy row-level security policies.
    """
    rows = []
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT ON (org_id) id, org_id "
                    "FROM users WHERE org_id IS NOT NULL "
                    "ORDER BY org_id, id"
                )
                org_reps = cur.fetchall()
                for user_id, org_id in org_reps:
                    if not set_rls_context(cur, conn, user_id, log_prefix=_LOG):
                        continue
                    # Creator may already be gone (deleted outside this process).
                    # A failed UPDATE aborts the transaction; don't drop every org's dispatch.
                    try:
                        # Returning the connection rolls back uncommitted work.
                        if reassign_actions_to_admin(cur, org_id):
                            conn.commit()
                    except Exception:
                        logger.exception(
                            "[ActionScheduler] Reassignment failed for org %s",
                            sanitize(org_id),
                        )
                        conn.rollback()
                        # Rollback drops session SETs that were not yet committed.
                        if not set_rls_context(cur, conn, user_id, log_prefix=_LOG):
                            continue
                    # Filter by org explicitly: if the DB role bypasses RLS, every
                    # iteration would otherwise return every org's actions.
                    cur.execute(_ACTIONS_QUERY, (org_id,))
                    rows.extend(cur.fetchall())
    except Exception:
        logger.exception("[ActionScheduler] Failed to query scheduled actions")
        return

    now = datetime.now(timezone.utc)
    dispatched = 0

    version = monitoring_version()
    for (action_id, org_id, created_by, system_key, interval_text, last_run_at, is_system, created_at,
         marked_monitor, mute_end, is_part) in rows:
        if not _version_runs(version, system_key, marked_monitor):
            continue
        # Read as text and checked here: a saved value outside the rule counts as not scheduled.
        interval_seconds = stored_interval(interval_text)
        if not (_is_due(interval_seconds, last_run_at, now) or _mute_ended(mute_end, last_run_at, now)):
            continue
        # A system's study makes the monitors of its parts together, each studied already and with checks that run
        # meanwhile (services/actions/monitor_parts.py): their first runs spread over the day as well.
        if ((is_system or is_part) and last_run_at is None and created_at is not None
                and now < _first_run_at(action_id, created_at, interval_seconds)):
            continue
        try:
            if marked_monitor and not _has_room(created_by):
                # A monitor that cannot start leaves no run, so it stays due. It
                # waits here for room instead of asking again every tick.
                continue
            from services.actions import coverage_scan_action
            if version == MONITORING_LEGACY and system_key == coverage_scan_action.SYSTEM_KEY:
                created_by = coverage_scan_action.owner_to_run_as(str(action_id), org_id, created_by)
                if not created_by:
                    continue
            from services.actions.executor import dispatch_action
            dispatch_action(
                action_id=str(action_id),
                user_id=created_by,
                trigger_context={"source": "schedule"},
            )
            dispatched += 1
        except Exception:
            logger.exception("[ActionScheduler] Failed to dispatch action %s", action_id)

    if dispatched:
        logger.info("[ActionScheduler] Dispatched %d scheduled action(s)", dispatched)
