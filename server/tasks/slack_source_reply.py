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


# incident.io opens the incident's channel and invites Aurora after the webhook, with
# no bound on how long after: keep looking past the window, a minute apart. An
# invitation later than that is caught by bot_joined_channel.
_INCIDENT_CHANNEL_WAIT = 60


def _next_lookup_delay(data, lookups, scan_started):
    if lookups >= MAX_THREAD_LOOKUPS:
        return None
    window_end = source_thread_window_end(data)
    if window_end is None or scan_started >= window_end:
        return _INCIDENT_CHANNEL_WAIT if data.get("source_type") == "incidentio" else None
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


def _after_failure(incident_id, error, errors):
    """The delivery's error count and the delay of its next attempt after `error`."""
    if isinstance(error, incident_channel.LookupContinues):
        # Slack limited the opening-post lookup after it had kept a later page: carry
        # on from there. Not an error, and bounded: every continuation reads a page more.
        delay = max(_INCIDENT_CHANNEL_WAIT, error.retry_after or 0)
        logger.info("Slack history of %s's channel rate limited; continuing in %ss", incident_id, delay)
        return errors, delay
    errors += 1
    delay = _next_error_delay(error, errors)
    logger.warning("Slack RCA delivery failed for %s (error %s, next delay %s)", incident_id,
                   errors, delay, exc_info=True)
    return errors, delay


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


def _incident_channel_target(client, org, team, data, target):
    """An incident with its own Slack channel gets the RCA there: under the post
    incident.io opened the channel with, or as its own message when thread replies
    are off or that post is gone. Looked up in that one channel, at any time after
    the webhook."""
    if data["source_type"] != "incidentio":
        return None, target
    info = incident_channel.membership(data.get("user_id"), client, data)
    if not info:
        # A target in a channel Aurora has since left is no target.
        return None, None if target and target.get("own") else target
    parent = None
    if get_org_preference(org, incident_channel.REPLY_IN_THREAD, default=True, strict=True):
        parent = incident_channel.incidentio_post(client, info, cache=get_redis_client())
    found = {"team": team, "channel": info["id"], "own": True}
    found.update({"ts": parent} if parent else {"in_channel": True})
    if target and target.get("channel") == found["channel"] and "post_attempted_at" in target:
        # An earlier attempt posted in this channel, perhaps under a post that has
        # since gone, or before thread replies were turned off: look for that post
        # wherever it may be before sending again.
        found["post_attempted_at"] = target["post_attempted_at"]
        earlier = target.get("attempted_ts") or target.get("ts")
        if earlier and earlier != found.get("ts"):
            found["attempted_ts"] = earlier
    return found, target


def _find_target(cur, client, org, team, data, target):
    incident_id = data["incident_id"]
    # users.conversations is scoped to the connected bot. A newly invited channel
    # can receive an alert before our channel registry has finished syncing.
    own, target = _incident_channel_target(client, org, team, data, target)
    if own:
        return own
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
        # These can announce the same alert in several Slack channels.
        preferred_channel = None
        if data["source_type"] in ("pagerduty", "gcpmonitoring", "vercel"):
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


def _delivery_id(incident_id):
    return str(uuid5(UUID(incident_id), "slack-source-reply"))


def _already_posted(client, target, incident_id):
    """The RCA an earlier attempt left, or None. Slack can accept a post whose response
    never arrives, so an attempt that follows one which reached the post looks first:
    in the target's thread, in the thread of an earlier target in the same channel,
    and in the channel itself where the RCA may be a message (its own message, also
    one sent before thread replies were turned back on, or a reply whose parent was
    gone when it arrived)."""
    from utils.notifications.slack_notification_service import find_source_rca_reply

    if "post_attempted_at" not in target:
        return None
    since = target["post_attempted_at"] - _CLOCK_MARGIN
    delivery_id = _delivery_id(incident_id)
    if target.get("in_channel") or target.get("own") or target.get("channel_attempted"):
        posted = incident_channel.find_posted(client, target["channel"], incident_channel.RCA_EVENT,
                                              delivery_id, since)
        if posted:
            return posted
    # The saved post too when the RCA now goes in the channel: an earlier attempt may
    # have replied under it before thread replies were turned off.
    for parent in dict.fromkeys(ts for ts in (target.get("ts"), target.get("attempted_ts")) if ts):
        posted = find_source_rca_reply(client, target["channel"], parent, delivery_id, since)
        if posted:
            return posted
    return None


def _post_as_message(client, target, data, incident_id, now):
    """The RCA as its own message in the target's channel. Returns its ts."""
    posted = _already_posted(client, target, incident_id)
    if posted:
        logger.info("Slack RCA for %s was already in Slack", incident_id)
    else:
        target.setdefault("post_attempted_at", now)
        target["channel_attempted"] = True  # a later attempt in the thread looks here too
        posted = incident_channel.send_rca(client, target["channel"], data, _delivery_id(incident_id))
    return posted["ts"]


def _post_in_thread(client, target, data, incident_id, now):
    """The RCA as a reply under the target post. Returns its ts, or None when Slack
    placed it outside the thread and it was removed."""
    from utils.notifications.slack_notification_service import send_source_rca_reply

    posted = _already_posted(client, target, incident_id)
    if posted:
        logger.info("Slack RCA reply for %s was already in Slack", incident_id)
        if target.get("own") and posted.get("thread_ts") in (None, posted["ts"]):
            target["in_channel"] = True  # a message: the post it was meant for was gone
        return posted["ts"]
    delivery_id = _delivery_id(incident_id)
    target.setdefault("post_attempted_at", now)
    result = send_source_rca_reply(client, target["channel"], target["ts"], data, delivery_id)
    if placed_thread_ts(result) == target["ts"]:
        return result["ts"]
    if target.get("own"):
        # The opening post went away between the lookup and the send. In the
        # incident's own channel a message is where the RCA goes without one: keep it.
        target["in_channel"] = True
        return result["ts"]
    # Slack can accept a reply as a channel post if the parent
    # disappears. Retain the ts until cleanup succeeds.
    target["unthreaded_ts"] = result["ts"]
    _remove_unthreaded_message(client, target)
    return None


def _post_rca(client, org, target, data, incident_id, now):
    """Place the RCA where the target and the workspace's thread setting say, and pin
    it when the channel is the incident's own and the workspace pins. Returns the
    RCA's ts, or None. Both settings are read before the post, so a failed read
    retries the delivery instead of leaving a posted RCA unpinned.

    In a shared channel the thread setting decides on every attempt, also after a
    send in the other mode failed; the incident's own channel is looked up again on
    every attempt, with the setting, by _incident_channel_target."""
    in_thread = get_org_preference(org, incident_channel.REPLY_IN_THREAD, default=True, strict=True)
    if not in_thread:
        target["in_channel"] = True
    elif not target.get("own"):
        target.pop("in_channel", None)
    pin = bool(target.get("own")) and get_org_preference(org, incident_channel.PIN, default=True, strict=True)
    post = _post_as_message if target.get("in_channel") else _post_in_thread
    reply_ts = post(client, target, data, incident_id, now)
    if reply_ts and pin:
        incident_channel.pin(client, target["channel"], reply_ts)
    return reply_ts


# After the first try: incident.io opens the channel and invites Aurora a little
# after the webhook that started the RCA. A later invitation is caught by
# bot_joined_channel.
_STARTED_RETRY_DELAYS = (20, 60, 180, 600)
_LOCK = "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))"
# Statuses of an investigation still going on. The notice says Aurora is investigating,
# so it is never posted once the investigation has ended, whether done or failed.
_INVESTIGATING = ("queued", "pending", "running", "analyzing", "summarizing")


def queue_started_notice(user_id, incident_id):
    post_started_notice.delay(user_id, incident_id)


@celery_app.task(name="tasks.slack_source_reply.started")
def post_started_notice(user_id, incident_id, attempt=0):
    if _post_started_notice(user_id, incident_id) and attempt < len(_STARTED_RETRY_DELAYS):
        post_started_notice.apply_async((user_id, incident_id, attempt + 1),
                                        countdown=_STARTED_RETRY_DELAYS[attempt])


def _started_notice_wanted(org):
    """Off unless the workspace turned it on, and never without the RCA post itself."""
    return bool(org) and all(get_org_preference(org, key, default=default, strict=True) for key, default in (
        (incident_channel.ANNOUNCE, False),
        ("slack_investigation_complete_notifications", True),
        (SOURCE_REPLY_PREFERENCES["incidentio"], True),
    ))


def _mark_started(user_id, incident_id, org, value):
    """On its own connection: the mark has to survive the attempt that wrote it."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, user_id)
        cur.execute("UPDATE incidents SET slack_started_ts=%s WHERE id=%s AND org_id=%s",
                    (value, incident_id, org))
        conn.commit()


def _started_mark(cur, incident_id, org):
    """What is on record for the notice of an incident that may still get one: None,
    or the mark of an attempt whose send may have reached Slack. False when there is
    nothing to do: the notice is posted, the RCA is already in Slack, or the
    investigation is not going on (done, failed, or never started)."""
    cur.execute("""SELECT slack_started_ts FROM incidents WHERE id=%s AND org_id=%s
                   AND source_type='incidentio' AND slack_source_reply_ts IS NULL
                   AND aurora_status IN %s""", (incident_id, org, _INVESTIGATING))
    row = cur.fetchone()
    if not row:
        return False
    mark = row[0]
    return False if mark and not mark.startswith("pending:") else mark


def _send_started_once(client, channel, data, mark, remember):
    """Post the notice, unless an earlier attempt's post is already in the channel.
    Returns its ts."""
    delivery_id = str(uuid5(UUID(data["incident_id"]), "slack-started-notice"))
    if mark:
        posted = incident_channel.find_posted(client, channel, incident_channel.STARTED_EVENT, delivery_id,
                                              float(mark.split(":", 1)[1]) - _CLOCK_MARGIN)
        if posted:
            return posted["ts"]
    else:
        remember("pending:%.6f" % time.time())
    return incident_channel.send_started(client, channel, data, delivery_id)["ts"]


def _started_notice_locked(cur, conn, user_id, org, incident_id):
    from utils.notifications.dispatcher import _get_incident_data

    cur.execute(_LOCK, ("source-reply:" + incident_id,))
    if not cur.fetchone()[0]:
        return True
    mark = _started_mark(cur, incident_id, org)
    if mark is False:
        return False
    data = _get_incident_data(incident_id, user_id)
    creds = get_credentials_from_db(user_id, "slack") or {}
    if not data or not creds.get("access_token"):
        return True  # both read None when a lookup fails as well: try again, within the retries
    client = SlackClient(creds["access_token"], retry_rate_limits=False)
    info = incident_channel.membership(user_id, client, data)
    if not info:
        return True
    # The investigation may have ended during those lookups: ask again just before the send.
    mark = _started_mark(cur, incident_id, org)
    if mark is False:
        return False
    ts = _send_started_once(client, info["id"], data, mark,
                            lambda value: _mark_started(user_id, incident_id, org, value))
    cur.execute("UPDATE incidents SET slack_started_ts=%s WHERE id=%s AND org_id=%s", (ts, incident_id, org))
    conn.commit()
    return False


def _post_started_notice(user_id, incident_id):
    """Say in the incident's own Slack channel that Aurora is investigating.
    Returns True when it is worth trying again later (no channel yet, not invited,
    something it needs could not be read, or the attempt failed).

    Holds the lock the RCA delivery holds, from the check to the send, so the notice
    can never land under a finished RCA. The mark written before the send carries
    its time: an attempt that follows one whose send may have reached Slack looks
    for that notice first, and a worker that died mid-send blocks nothing."""
    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
            org = set_rls_context(cur, conn, user_id)
            if not org:
                return True  # the org lookup can fail for a moment: try again, within the retries
            if not _started_notice_wanted(org):
                return False
            return _started_notice_locked(cur, conn, user_id, org, incident_id)
    except Exception:
        logger.warning("Slack started notice failed for %s", incident_id, exc_info=True)
        return True


@celery_app.task(name="tasks.slack_source_reply.joined")
def bot_joined_channel(user_id, channel):
    _bot_joined_channel(user_id, channel)


# One incident.io call per incident asked about, on every channel Aurora is invited to.
_JOIN_LOOKBACK = "7 days"
_JOIN_LOOKUPS = 50


def _resolve_recent_channels(user_id, org, channel):
    """Incidents that finished before incident.io had opened their channel have none
    on record (or a placeholder stored before placeholders were refused): ask again now that Aurora was invited to `channel`, newest first, until
    one of them turns out to be that channel's incident."""
    from utils.notifications.dispatcher import _get_incident_data

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, user_id)
        cur.execute("""SELECT user_id, id FROM incidents WHERE org_id=%s AND source_type='incidentio'
                       AND (slack_incident_channel IS NULL OR slack_incident_channel !~ %s)
                       AND slack_source_reply_ts IS NULL
                       AND created_at > NOW() - %s::interval ORDER BY created_at DESC LIMIT %s""",
                    (org, incident_channel.CHANNEL_ID_PATTERN, _JOIN_LOOKBACK, _JOIN_LOOKUPS))
        unresolved = cur.fetchall()
    for owner, incident in unresolved:
        data = _get_incident_data(str(incident), owner)
        if data and incident_channel.resolve(owner, data) == channel:
            return


def _bot_joined_channel(user_id, channel):
    """Aurora was invited to a channel. When it is the channel of an incident Aurora
    investigated or is investigating, say so there: the RCA if it is done, else the notice."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
    if not org:
        return
    _resolve_recent_channels(user_id, org, channel)
    queue_for_incident_channel(user_id, channel)


def queue_for_incident_channel(user_id, channel, notices=True):
    """Queue what the incidents of this Slack channel are owed: the RCA if it is done,
    else the notice (unless `notices` is False). Each checks for itself that Aurora is
    in the channel. Called on an invitation, and when a later incident.io webhook of
    the incident names the channel."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
        if not org:
            return
        cur.execute("""SELECT user_id, id, aurora_status='complete' AND rca_unfinished_reason IS NULL
                       FROM incidents WHERE org_id=%s AND source_type='incidentio'
                       AND slack_incident_channel=%s AND slack_source_reply_ts IS NULL
                       AND created_at > NOW() - %s::interval""", (org, channel, _JOIN_LOOKBACK))
        rows = cur.fetchall()
    for owner, incident, done in rows:
        if done:
            queue_source_reply(owner, str(incident), again=True)
        elif notices:
            queue_started_notice(owner, str(incident))


@celery_app.task(name="tasks.slack_source_reply.deliver")
def deliver_source_reply(user_id, incident_id):
    _deliver_source_reply(user_id, incident_id)


def _deliver_source_reply(user_id, incident_id):
    """The task body, outside the decorator so it runs without Celery (stubbed in CI)."""
    from utils.notifications.dispatcher import _get_incident_data

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
        if not org:
            return
        # Serialize immediate, sweep and redelivered tasks without locking an incident
        # row that the standard notification service updates on its own connection.
        cur.execute(_LOCK, ("source-reply:" + incident_id,))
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
                    if target:
                        reply_ts = _post_rca(client, org, target, data, incident_id, scan_started)
                    else:
                        lookups = attempts - errors + 1
                        retry_delay = _next_lookup_delay(data, lookups, scan_started)
                        if retry_delay is None:
                            logger.info("No matching Slack thread for %s after %s lookups", incident_id, lookups)
        except Exception as error:
            errors, retry_delay = _after_failure(incident_id, error, errors)
        cur.execute("""UPDATE incidents SET slack_source_reply_ts=%s, slack_source_target=%s,
                       slack_source_reply_attempts=slack_source_reply_attempts+1, slack_source_reply_errors=%s,
                       slack_source_reply_due=clock_timestamp() + %s * interval '1 second'
                       WHERE id=%s AND org_id=%s""",
                    (reply_ts, json.dumps(target) if target else None, errors, retry_delay, incident_id, org))
        conn.commit()
