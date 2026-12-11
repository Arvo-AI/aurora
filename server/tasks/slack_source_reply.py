"""Deliver the completed RCA beneath its source post, including late posts and retries."""
import json
import logging
import time
from uuid import UUID, uuid5

from requests import HTTPError

from celery_config import celery_app
from connectors.slack_connector.client import SlackAPIError, SlackClient, SlackRateLimited
from utils.auth.stateless_auth import get_credentials_from_db, get_org_preference, set_rls_context
from utils.cache.redis_client import get_redis_client
from utils.db.connection_pool import db_pool
from utils.notifications import incident_channel
from utils.notifications.slack_alert_match import SOURCE_REPLY_PREFERENCES, find_source_thread, source_thread_window_end
from utils.notifications.slack_threading import placed_thread_ts

logger = logging.getLogger(__name__)
MAX_THREAD_LOOKUPS = 10
MAX_DELIVERY_ERRORS = 5
# Slack stamps a message with its own clock: look this many seconds before our first post.
_CLOCK_MARGIN = 60
_PERMANENT_SLACK_ERRORS = {
    "account_inactive", "channel_not_found", "invalid_auth", "is_archived",
    "missing_scope", "not_allowed_token_type", "not_authed", "not_in_channel",
    "token_expired", "token_revoked", "no_permission", "restricted_action",
    "cannot_reply_to_message", "restricted_action_thread_locked",
    "restricted_action_non_threadable_channel", "thread_not_found",
    "invalid_arguments", "invalid_blocks", "msg_too_long", "cant_delete_message",
}


def _next_lookup_delay(data, lookups, scan_started):
    window_end = source_thread_window_end(data)
    if window_end is None or scan_started >= window_end or lookups >= MAX_THREAD_LOOKUPS:
        return None
    # A post can arrive after its channel was scanned. Reserve a final scan
    # that starts once the window closes.
    remaining = max(0, window_end - time.time())
    return remaining if lookups == MAX_THREAD_LOOKUPS - 1 else min(30, remaining)


def _next_error_delay(error, errors):
    if errors >= MAX_DELIVERY_ERRORS:
        return None
    if isinstance(error, SlackAPIError) and error.error in _PERMANENT_SLACK_ERRORS:
        return None
    delay = 30 * 2 ** (errors - 1)
    if isinstance(error, SlackRateLimited):
        return max(delay, error.retry_after or 0)
    if isinstance(error, HTTPError) and error.response is not None:
        response = error.response
        if response.status_code == 429:
            try:
                return max(delay, int(response.headers["Retry-After"]))
            except (KeyError, TypeError, ValueError):
                return delay
        if 400 <= response.status_code < 500 and response.status_code not in (408, 409, 425):
            return None
    return delay


def queue_source_reply(user_id, incident_id, again=False):
    """`again`: a delivery that found nowhere to post gets another go, because Aurora
    has since been invited to the incident's channel."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
        if not org:
            return
        cur.execute("""UPDATE incidents SET slack_source_reply_due = NOW()
                       WHERE id=%s AND user_id=%s AND org_id=%s
                       AND aurora_status='complete' AND rca_unfinished_reason IS NULL
                       AND (slack_source_reply_attempts=0 OR %s)
                       AND slack_source_reply_ts IS NULL AND slack_source_reply_due IS NULL""",
                    (incident_id, user_id, org, again))
        queued = cur.rowcount
        conn.commit()
    if queued:
        deliver_source_reply.delay(user_id, incident_id)


@celery_app.task(name="tasks.slack_source_reply.retry_due")
def retry_due_source_replies():
    from services.detection.runner import _for_each_org

    def collect(cur, conn, _user, org_id):
        cur.execute("SELECT user_id, id FROM incidents WHERE org_id=%s AND slack_source_reply_due <= NOW()",
                    (org_id,))
        for owner, incident in cur.fetchall():
            deliver_source_reply.delay(owner, str(incident))

    _for_each_org(collect, "retrying due Slack source replies")


def _incident_channel_target(client, team, data, target):
    """An incident with its own Slack channel gets the RCA there, not under a post."""
    if data["source_type"] != "incidentio":
        return None
    own = incident_channel.member_channel(data.get("user_id"), client, data)
    if not own:
        return None
    kept = target if target and target.get("in_channel") and target["channel"] == own else {}
    return dict(kept, team=team, channel=own, in_channel=True)


def _find_target(cur, client, org, team, data, target):
    incident_id = data["incident_id"]
    # users.conversations is scoped to the connected bot. A newly invited channel
    # can receive an alert before our channel registry has finished syncing.
    own = _incident_channel_target(client, team, data, target)
    if own:
        return own
    if target and target.get("in_channel"):
        target = None
    channels = [ch["id"] for ch in client.list_bot_channels() if not ch.get("is_archived")]
    if target and target["channel"] not in channels:
        target = None
    if not target and channels:
        # A single Slack post is also ambiguous when two incoming alerts
        # can both claim it (e.g. Sentry refires the same issue).
        cur.execute("""SELECT alert_title, alert_metadata FROM incidents
                       WHERE org_id=%s AND source_type=%s AND id<>%s
                       AND created_at BETWEEN %s - interval '6 minutes' AND %s + interval '6 minutes'
                       AND (alert_metadata->>'correlation_key') IS NOT DISTINCT FROM %s""",
                    (org, data["source_type"], incident_id, data["created_at"], data["created_at"],
                     data["alert_metadata"].get("correlation_key")))
        competing = [dict(source_type=data["source_type"], alert_title=title, alert_metadata=meta)
                     for title, meta in cur.fetchall()]
        # PagerDuty can announce the same incident in several Slack channels.
        preferred_channel = None
        if data["source_type"] == "pagerduty":
            preferred_channel = get_org_preference(org, "slack_incidents_channel_id", strict=True)
        match = find_source_thread(client, channels, team, data, competing=competing,
                                   cache=get_redis_client(), org=org, preferred_channel=preferred_channel)
        if match:
            target = dict(team=team, channel=match[0], ts=match[1])
    return target


def _remove_unthreaded_message(client, target):
    try:
        client.delete_message(target["channel"], target["unthreaded_ts"])
    except SlackAPIError as error:
        if error.error != "message_not_found":
            raise
    del target["unthreaded_ts"]


def _post_in_incident_channel(client, target, data, incident_id, now):
    """The RCA as a pinned message in the incident's own channel. Returns its ts."""
    delivery_id = str(uuid5(UUID(incident_id), "slack-source-reply"))
    posted = "post_attempted_at" in target and incident_channel.find_rca(
        client, target["channel"], delivery_id, target["post_attempted_at"] - _CLOCK_MARGIN)
    if posted:
        logger.info("Slack RCA for %s was already in its incident channel", incident_id)
    else:
        target.setdefault("post_attempted_at", now)
        posted = incident_channel.send_rca(client, target["channel"], data, delivery_id)
    incident_channel.pin(client, target["channel"], posted["ts"])
    return posted["ts"]


# After the first try: incident.io opens the channel and invites Aurora a little
# after the webhook that started the RCA. A later invitation is caught by
# bot_joined_channel.
_STARTED_RETRY_DELAYS = (20, 60, 180, 600)


def queue_started_notice(user_id, incident_id):
    post_started_notice.delay(user_id, incident_id)


@celery_app.task(name="tasks.slack_source_reply.started")
def post_started_notice(user_id, incident_id, attempt=0):
    if _post_started_notice(user_id, incident_id) and attempt < len(_STARTED_RETRY_DELAYS):
        post_started_notice.apply_async((user_id, incident_id, attempt + 1),
                                        countdown=_STARTED_RETRY_DELAYS[attempt])


def _post_started_notice(user_id, incident_id):
    """Say in the incident's own Slack channel that Aurora is investigating.
    Returns True when it is worth trying again later (no channel yet, or not invited)."""
    from utils.notifications.dispatcher import _get_incident_data

    try:
        data = _get_incident_data(incident_id, user_id)
        if not data or data.get("source_type") != "incidentio" or data.get("aurora_status") == "complete":
            return False
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org = set_rls_context(cur, conn, user_id)
        # The same two switches that govern the RCA post.
        if not org or not (
                get_org_preference(org, "slack_investigation_complete_notifications", default=True, strict=True)
                and get_org_preference(org, SOURCE_REPLY_PREFERENCES["incidentio"], default=True, strict=True)):
            return False
        creds = get_credentials_from_db(user_id, "slack") or {}
        if not creds.get("access_token"):
            return False
        client = SlackClient(creds["access_token"], retry_rate_limits=False)
        channel = incident_channel.member_channel(user_id, client, data)
        if not channel:
            return True
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            set_rls_context(cur, conn, user_id)
            cur.execute("""UPDATE incidents SET slack_started_ts='pending'
                           WHERE id=%s AND org_id=%s AND slack_started_ts IS NULL
                           AND slack_source_reply_ts IS NULL AND aurora_status IS DISTINCT FROM 'complete'""",
                        (incident_id, org))
            claimed = cur.rowcount
            conn.commit()
            if not claimed:
                return False
            ts = None
            try:
                text, blocks = incident_channel.started_message(data)
                ts = client.send_message(channel=channel, text=text, blocks=blocks)["ts"]
            finally:
                cur.execute("UPDATE incidents SET slack_started_ts=%s WHERE id=%s AND org_id=%s",
                            (ts, incident_id, org))
                conn.commit()
        return False
    except Exception:
        logger.warning("Slack started notice failed for %s", incident_id, exc_info=True)
        return True


@celery_app.task(name="tasks.slack_source_reply.joined")
def bot_joined_channel(user_id, channel):
    _bot_joined_channel(user_id, channel)


def _bot_joined_channel(user_id, channel):
    """Aurora was invited to a channel. When it is the channel of an incident Aurora
    investigated or is investigating, say so there: the RCA if it is done, else the notice."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
        if not org:
            return
        cur.execute("""SELECT user_id, id, aurora_status='complete' AND rca_unfinished_reason IS NULL
                       FROM incidents WHERE org_id=%s AND source_type='incidentio'
                       AND slack_incident_channel=%s AND slack_source_reply_ts IS NULL
                       AND created_at > NOW() - interval '7 days'""", (org, channel))
        rows = cur.fetchall()
    for owner, incident, done in rows:
        if done:
            queue_source_reply(owner, str(incident), again=True)
        else:
            queue_started_notice(owner, str(incident))


@celery_app.task(name="tasks.slack_source_reply.deliver")
def deliver_source_reply(user_id, incident_id):
    _deliver_source_reply(user_id, incident_id)


def _deliver_source_reply(user_id, incident_id):
    """The task body, outside the decorator so it runs without Celery (stubbed in CI)."""
    from utils.notifications.dispatcher import _get_incident_data
    from utils.notifications.slack_notification_service import find_source_rca_reply, send_source_rca_reply

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
        if not org:
            return
        # Serialize immediate, sweep and redelivered tasks without locking an incident
        # row that the standard notification service updates on its own connection.
        cur.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", ("source-reply:" + incident_id,))
        if not cur.fetchone()[0]:
            return
        cur.execute("""SELECT slack_source_reply_attempts, slack_source_reply_errors, slack_source_target
                       FROM incidents WHERE id=%s AND org_id=%s AND user_id=%s
                       AND EXISTS (SELECT 1 FROM users u WHERE u.id=incidents.user_id AND u.org_id=incidents.org_id)
                       AND slack_source_reply_due <= NOW() AND slack_source_reply_ts IS NULL""",
                    (incident_id, org, user_id))
        row = cur.fetchone()
        if not row:
            return
        attempts, errors, target = row
        reply_ts = None
        retry_delay = None
        try:
            data = _get_incident_data(incident_id, user_id)
            if not data:
                raise ValueError("Incident unavailable for Slack reply")
            cleanup_pending = target and target.get("unthreaded_ts")
            reply_pref = SOURCE_REPLY_PREFERENCES.get(data.get("source_type"))
            if cleanup_pending or (
                reply_pref and data["aurora_status"] == "complete" and not data.get("unfinished_reason")
                and get_org_preference(org, "slack_investigation_complete_notifications", default=True, strict=True)
                and get_org_preference(org, reply_pref, default=True, strict=True)
            ):
                creds = get_credentials_from_db(user_id, "slack") or {}
                if not creds.get("access_token") or not creds.get("team_id"):
                    raise ValueError("Slack workspace credentials unavailable")
                client = SlackClient(creds["access_token"], retry_rate_limits=False)
                team = creds["team_id"]
                if target and target.get("team") != team:
                    logger.warning("Stopping Slack RCA delivery for %s: workspace changed", incident_id)
                elif cleanup_pending:
                    _remove_unthreaded_message(client, target)
                else:
                    if not data.get("aurora_summary"):
                        raise ValueError("Completed RCA text unavailable")
                    scan_started = time.time()
                    target = _find_target(cur, client, org, team, data, target)
                    if target and target.get("in_channel"):
                        reply_ts = _post_in_incident_channel(client, target, data, incident_id, scan_started)
                    elif target:
                        delivery_id = str(uuid5(UUID(incident_id), "slack-source-reply"))
                        # Slack can accept a post whose response never arrives. An attempt
                        # that follows one which reached the post looks for that reply first.
                        posted = "post_attempted_at" in target and find_source_rca_reply(
                            client, target["channel"], target["ts"], delivery_id,
                            target["post_attempted_at"] - _CLOCK_MARGIN)
                        if posted:
                            logger.info("Slack RCA reply for %s was already in its thread", incident_id)
                            reply_ts = posted["ts"]
                        else:
                            target.setdefault("post_attempted_at", scan_started)
                            result = send_source_rca_reply(client, target["channel"], target["ts"], data, delivery_id)
                            if placed_thread_ts(result) == target["ts"]:
                                reply_ts = result["ts"]
                            else:
                                # Slack can accept a reply as a channel post if the parent
                                # disappears. Retain the ts until cleanup succeeds.
                                target["unthreaded_ts"] = result["ts"]
                                _remove_unthreaded_message(client, target)
                    else:
                        lookups = attempts - errors + 1
                        retry_delay = _next_lookup_delay(data, lookups, scan_started)
                        if retry_delay is None:
                            logger.info("No matching Slack thread for %s after %s lookups", incident_id, lookups)
        except Exception as error:
            errors += 1
            retry_delay = _next_error_delay(error, errors)
            logger.warning("Slack RCA delivery failed for %s (error %s, next delay %s)", incident_id,
                           errors, retry_delay, exc_info=True)
        cur.execute("""UPDATE incidents SET slack_source_reply_ts=%s, slack_source_target=%s,
                       slack_source_reply_attempts=slack_source_reply_attempts+1, slack_source_reply_errors=%s,
                       slack_source_reply_due=clock_timestamp() + %s * interval '1 second'
                       WHERE id=%s AND org_id=%s""",
                    (reply_ts, json.dumps(target) if target else None, errors, retry_delay, incident_id, org))
        conn.commit()
