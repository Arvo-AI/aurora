"""Periodic task to dispatch scheduled actions."""
import hashlib
import logging
from datetime import datetime, timedelta, timezone

from celery_config import celery_app
from services.actions.ownership import reassign_actions_to_admin
from utils.db.connection_pool import db_pool
from utils.auth.stateless_auth import set_rls_context
from utils.log_sanitizer import sanitize

logger = logging.getLogger(__name__)

_ACTIONS_QUERY = """
    SELECT a.id, a.org_id, a.created_by, a.system_key,
           (a.trigger_config->>'interval_seconds')::int AS interval_seconds,
           MAX(r.started_at) AS last_run_at, a.is_system, a.created_at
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


def _seed_missing_system_actions(cur, org_id: str, fallback_user_id: str) -> int:
    """Give the org any built-in action it doesn't have yet. Returns how many were added.

    Built-in actions are rows per org, so one added in a release reaches an org
    only when its rows are seeded. That used to happen only when someone loaded
    the action list or resolved an incident, so a new built-in (e.g. the
    Monitoring Coverage Scan) could stay missing for most orgs indefinitely.
    Checking here, every minute, makes it reach every org, existing and new.
    The check is one query; seeding runs only when a key is missing.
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


def _first_run_at(action_id, created_at, interval_seconds):
    """When a built-in action that has never run is first due.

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
                    if not set_rls_context(cur, conn, user_id, log_prefix="[ActionScheduler]"):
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
                        if not set_rls_context(cur, conn, user_id, log_prefix="[ActionScheduler]"):
                            continue
                    try:
                        if _seed_missing_system_actions(cur, org_id, user_id):
                            logger.info("[ActionScheduler] Seeded missing built-in actions for org %s",
                                        sanitize(org_id))
                    except Exception:
                        logger.exception("[ActionScheduler] Seeding built-in actions failed for org %s",
                                         sanitize(org_id))
                        conn.rollback()
                        if not set_rls_context(cur, conn, user_id, log_prefix="[ActionScheduler]"):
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

    for action_id, org_id, created_by, system_key, interval_seconds, last_run_at, is_system, created_at in rows:
        if not _is_due(interval_seconds, last_run_at, now):
            continue
        if (is_system and last_run_at is None and created_at is not None
                and now < _first_run_at(action_id, created_at, interval_seconds)):
            continue
        try:
            from services.actions import coverage_scan_action
            if system_key == coverage_scan_action.SYSTEM_KEY:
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
