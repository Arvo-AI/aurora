"""Deliver the completed RCA beneath its source post, including late posts and retries,
and post it again in an incident's own channel when a follow-up changed it."""
import hashlib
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
from utils.notifications import incident_channel, person_alerts, rca_change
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
    has since been invited to the incident's channel.

    For an incident that finished with a report. Also while a follow-up has that
    report written again (the incident is then 'running' or 'summarizing'): the
    delivery waits for it. Queued only when complete, an invitation that came
    during a follow-up left the first RCA unposted for good."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
        if not org:
            return
        cur.execute("""UPDATE incidents SET slack_source_reply_due = NOW()
                       WHERE id=%s AND user_id=%s AND org_id=%s
                       AND rca_unfinished_reason IS NULL AND (aurora_status='complete' OR (
                           aurora_status IN ('running', 'summarizing') AND EXISTS (
                               SELECT 1 FROM incident_lifecycle_events e
                               WHERE e.incident_id=incidents.id AND e.event_type='rca_completed')))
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

    alerts = []

    def collect(cur, conn, user, org_id):
        cur.execute("SELECT user_id, id FROM incidents WHERE org_id=%s AND slack_source_reply_due <= NOW()",
                    (org_id,))
        for owner, incident in cur.fetchall():
            deliver_source_reply.delay(owner, str(incident))
        cur.execute("SELECT user_id, id FROM incidents WHERE org_id=%s AND slack_rca_update_due <= NOW()",
                    (org_id,))
        for owner, incident in cur.fetchall():
            deliver_rca_update.delay(owner, str(incident))
        cur.execute("SELECT 1 FROM incidents WHERE org_id=%s AND person_alert_due <= NOW() LIMIT 1", (org_id,))
        if cur.fetchone():
            alerts.append(user)

    _for_each_org(collect, "retrying due Slack source replies")
    # Sent here, after every organization's replies are queued: this can take a while.
    for user in alerts:
        try:
            person_alerts.send_due(user)
        except Exception:
            logger.exception("Could not send the due alerts of an organization")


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


def _delivery_id(incident_id, post="slack-source-reply"):
    """Each update of an incident's RCA is a post of its own, with its own name: with
    the first post's id, the look for a post that Slack already has would find the
    first post."""
    return str(uuid5(UUID(incident_id), post))


def _already_posted(client, target, delivery_id):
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


def _post_as_message(client, target, data, delivery_id, now):
    """The RCA as its own message in the target's channel. Returns its ts."""
    posted = _already_posted(client, target, delivery_id)
    if posted:
        logger.info("Slack RCA for %s was already in Slack", data["incident_id"])
    else:
        target.setdefault("post_attempted_at", now)
        target["channel_attempted"] = True  # a later attempt in the thread looks here too
        posted = incident_channel.send_rca(client, target["channel"], data, delivery_id)
    return posted["ts"]


def _post_in_thread(client, target, data, delivery_id, now):
    """The RCA as a reply under the target post. Returns its ts, or None when Slack
    placed it outside the thread and it was removed."""
    from utils.notifications.slack_notification_service import send_source_rca_reply

    posted = _already_posted(client, target, delivery_id)
    if posted:
        logger.info("Slack RCA reply for %s was already in Slack", data["incident_id"])
        if target.get("own") and posted.get("thread_ts") in (None, posted["ts"]):
            target["in_channel"] = True  # a message: the post it was meant for was gone
        return posted["ts"]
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


def _post_rca(client, org, target, data, delivery_id, now, replaces=None):
    """Place the RCA where the target and the workspace's thread setting say, and pin
    it when the channel is the incident's own and the workspace pins. Returns the
    RCA's ts, or None. Both settings are read before the post, so a failed read
    retries the delivery instead of leaving a posted RCA unpinned.

    `replaces`: the ts of each pinned RCA this one updates. The pin moves to the new
    one: taken off them only once the new one is pinned, so an RCA stays pinned
    throughout. target["pinned"] then names the new one, and target["still_pinned"]
    those Slack could not be asked to unpin this time.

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
    reply_ts = post(client, target, data, delivery_id, now)
    if reply_ts and pin and incident_channel.pin(client, target["channel"], reply_ts):
        target["pinned"] = reply_ts
        still_pinned = [
            ts for ts in dict.fromkeys(replaces or ()) if ts != reply_ts
            and not incident_channel.unpin(client, target["channel"], ts)
        ]
        if still_pinned:
            target["still_pinned"] = still_pinned
    return reply_ts


# After the first try: incident.io opens the channel and invites Aurora a little
# after the webhook that started the RCA. A later invitation is caught by
# bot_joined_channel.
_STARTED_RETRY_DELAYS = (20, 60, 180, 600)
_LOCK = "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))"


def _locked(cur, incident_id):
    """Take the incident's delivery lock for this transaction: one post at a time, the
    first RCA or an update of it. False when another worker holds it."""
    cur.execute(_LOCK, ("source-reply:" + incident_id,))
    return cur.fetchone()[0]


# Statuses of an investigation still going on. The notice says Aurora is investigating,
# so it is never posted once the investigation has ended, whether done or failed.
_INVESTIGATING = ("queued", "pending", "running", "analyzing", "summarizing")
# A follow-up on a finished incident puts it back in those statuses while it runs and
# writes the report again. A delivery that comes due meanwhile looks again this often,
# for as long as the incident was touched within _FOLLOW_UP_LIMIT: a run that died
# without leaving them is not waited for.
_FOLLOW_UP_WAIT = 60
_FOLLOW_UP_LIMIT = "2 hours"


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

    if not _locked(cur, incident_id):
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
        # The RCA is owed as queue_source_reply has it: also during a follow-up's rewrite.
        cur.execute("""SELECT user_id, id,
                       rca_unfinished_reason IS NULL AND (aurora_status='complete' OR (
                           aurora_status IN ('running', 'summarizing') AND EXISTS (
                               SELECT 1 FROM incident_lifecycle_events e
                               WHERE e.incident_id=incidents.id AND e.event_type='rca_completed')))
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
        if not _locked(cur, incident_id):
            return
        cur.execute("""SELECT slack_source_reply_attempts, slack_source_reply_errors, slack_source_target,
                       updated_at > NOW() - %s::interval, slack_rca_posted_summary
                       FROM incidents WHERE id=%s AND org_id=%s AND user_id=%s
                       AND EXISTS (SELECT 1 FROM users u WHERE u.id=incidents.user_id AND u.org_id=incidents.org_id)
                       AND slack_source_reply_due <= NOW() AND slack_source_reply_ts IS NULL""",
                    (_FOLLOW_UP_LIMIT, incident_id, org, user_id))
        row = cur.fetchone()
        if not row:
            return
        attempts, errors, target, touched, snapshot = row
        reply_ts = None
        retry_delay = None
        posted = None
        attempted = 1
        try:
            data = _get_incident_data(incident_id, user_id)
            if not data:
                raise ValueError("Incident unavailable for Slack reply")
            cleanup_pending = target and target.get("unthreaded_ts")
            reply_pref = SOURCE_REPLY_PREFERENCES.get(data.get("source_type"))
            if not cleanup_pending and touched and data["aurora_status"] in _INVESTIGATING:
                # Queued for a finished RCA, so a follow-up is running on the incident.
                # The RCA is still owed: stay due, and spend none of the lookups.
                retry_delay, attempted = _FOLLOW_UP_WAIT, 0
            elif cleanup_pending or (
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
                        if target.get("own"):
                            # What a later report is compared with. Kept from the first attempt on:
                            # a retry may find that attempt's post in Slack, with its report.
                            posted = snapshot or data["aurora_summary"]
                            data = dict(data, aurora_summary=posted)
                        reply_ts = _post_rca(client, org, target, data, _delivery_id(incident_id), scan_started)
                    else:
                        lookups = attempts - errors + 1
                        retry_delay = _next_lookup_delay(data, lookups, scan_started)
                        if retry_delay is None:
                            logger.info("No matching Slack thread for %s after %s lookups", incident_id, lookups)
        except Exception as error:
            errors, retry_delay = _after_failure(incident_id, error, errors)
        # A report written while this delivery ran was not queued as an update, since
        # nothing was posted yet: when the report is no longer the one posted, it is due.
        cur.execute("""UPDATE incidents SET slack_source_reply_ts=sent.ts, slack_source_target=%s,
                       slack_source_reply_attempts=slack_source_reply_attempts+%s, slack_source_reply_errors=%s,
                       slack_source_reply_due=clock_timestamp() + %s * interval '1 second',
                       slack_rca_posted_summary=COALESCE(sent.report, slack_rca_posted_summary),
                       slack_rca_update_due=CASE
                           WHEN sent.ts IS NOT NULL AND sent.report IS NOT NULL
                                AND aurora_summary IS DISTINCT FROM sent.report THEN clock_timestamp()
                           ELSE slack_rca_update_due END
                       FROM (SELECT %s::varchar AS ts, %s::text AS report) sent
                       WHERE id=%s AND org_id=%s""",
                    (json.dumps(target) if target else None, attempted, errors, retry_delay, reply_ts, posted,
                     incident_id, org))
        conn.commit()


# --- the RCA again, when a follow-up changed it -------------------------------------------

# Follow-ups come in bursts while people work an incident: the changes of these
# seconds after the first one make one post.
_UPDATE_BATCH_SECONDS = 180
# The org's usage limit refused the comparison: nothing was judged, so the update
# stays due and is asked about again this often, this many times (four hours).
_REFUSED_WAIT = 900
_MAX_REFUSALS = 16
# Earlier RCAs whose pin Slack could not be asked to take off, tried again with
# the next update: the newest few, so the record of an incident stays small.
_MAX_STALE_PINS = 5


def queue_rca_update(user_id, incident_id):
    """A follow-up wrote the RCA of this incident again. When Aurora posted the RCA
    in the incident's own Slack channel and the report is no longer the one posted,
    have it compared, and posted again if its root cause or fix changed.

    Due a few minutes from the first change, and not moved by later ones: one post
    for a burst of follow-ups, and never held off for good by a busy channel. The
    sweep delivers it, as the incident's owner: a follow-up runs as whoever asked.
    Also while the next follow-up has the report written yet again: the delivery
    waits for that one, and still has this report to post should it fail.
    Nothing is queued for an RCA posted before reports were recorded
    (slack_rca_posted_summary): there is nothing to compare it with."""
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
        if not org:
            return
        cur.execute("""UPDATE incidents SET slack_rca_update_due = NOW() + %s * interval '1 second'
                       WHERE id=%s AND org_id=%s AND slack_rca_update_due IS NULL
                       AND slack_source_reply_ts IS NOT NULL AND slack_rca_posted_summary IS NOT NULL
                       AND aurora_status IN ('complete', 'summarizing') AND rca_unfinished_reason IS NULL
                       AND aurora_summary IS DISTINCT FROM slack_rca_posted_summary""",
                    (_UPDATE_BATCH_SECONDS, incident_id, org))
        conn.commit()


def _post_update(org, user_id, data, first, state, pending, now):
    """One attempt at the update. Returns the ts of the post, or None when there is
    nothing to post.

    `first`: (ts, target, report) of the RCA's first post. `state`: the updates
    posted so far, {"count", "ts"}. `pending`: what this update's attempts keep.
    `data["aurora_summary"]`: the report of this update."""
    first_ts, first_target, posted = first
    summary = data.get("aurora_summary")
    reply_pref = SOURCE_REPLY_PREFERENCES.get(data.get("source_type"))
    if not (
        reply_pref and data["aurora_status"] == "complete" and not data.get("unfinished_reason")
        and summary and posted and (first_target or {}).get("own")
        and get_org_preference(org, "slack_investigation_complete_notifications", default=True, strict=True)
        and get_org_preference(org, reply_pref, default=True, strict=True)
    ):
        return None
    # Asked once per report: an attempt that follows a failed post has the answer
    # of the one before.
    of = hashlib.sha256(summary.encode()).hexdigest()
    if pending.get("of") != of:
        pending["change"] = rca_change.describe(user_id, org, posted, summary)
        pending["of"] = of
    if not pending["change"]:
        logger.info("Follow-up left the root cause and fix of %s as posted", data["incident_id"])
        return None
    creds = get_credentials_from_db(user_id, "slack") or {}
    if not creds.get("access_token") or not creds.get("team_id"):
        raise ValueError("Slack workspace credentials unavailable")
    team = creds["team_id"]
    if first_target.get("team") != team:
        logger.warning("No Slack RCA update for %s: workspace changed", data["incident_id"])
        return None
    client = SlackClient(creds["access_token"], retry_rate_limits=False)
    # Where the first post went is looked up again, with the thread setting of today.
    target, _ = _incident_channel_target(client, org, team, data, pending.get("target"))
    if not target:
        return None  # Aurora is no longer in the incident's channel
    # One update, one report: a retry may find this attempt's post in Slack, so it
    # stays with this report. A newer one is the next update.
    pending["target"], pending["report"] = target, summary
    delivery_id = _delivery_id(data["incident_id"], f"slack-rca-update-{state.get('count', 0) + 1}")
    # The pin to move is on the last RCA that could be pinned, not on the last one
    # posted. With it go the pins an earlier update could not take off.
    reply_ts = _post_rca(client, org, target, dict(data, rca_change=pending["change"]), delivery_id, now,
                         replaces=[*state.get("still_pinned", ()), state.get("pinned") or first_ts])
    still_pinned = target.pop("still_pinned", [])
    if reply_ts and target.pop("pinned", None):
        state["pinned"] = reply_ts
        state.pop("still_pinned", None)
        if still_pinned:
            state["still_pinned"] = still_pinned[-_MAX_STALE_PINS:]
    return reply_ts


@celery_app.task(name="tasks.slack_source_reply.update")
def deliver_rca_update(user_id, incident_id):
    _deliver_rca_update(user_id, incident_id)


def _after_failed_update(incident_id, error, pending):
    """Count the failure in *pending* and say how long to wait, or None to give up."""
    if isinstance(error, rca_change.Refused):
        pending["refused"] = pending.get("refused", 0) + 1
        return _REFUSED_WAIT if pending["refused"] < _MAX_REFUSALS else None
    pending["errors"], retry_delay = _after_failure(incident_id, error, pending.get("errors", 0))
    return retry_delay


def _deliver_rca_update(user_id, incident_id):
    """Post the RCA again when its root cause or fix is no longer what Slack has.

    Its due time, its errors and where it posted are kept apart from the first
    post's (slack_rca_update_due, slack_rca_update), under the same lock."""
    from utils.notifications.dispatcher import _get_incident_data

    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        org = set_rls_context(cur, conn, user_id)
        if not org or not _locked(cur, incident_id):
            return
        cur.execute("""SELECT slack_source_reply_ts, slack_source_target, slack_rca_posted_summary,
                       COALESCE(slack_rca_update, '{}'::jsonb), updated_at > NOW() - %s::interval, aurora_summary
                       FROM incidents WHERE id=%s AND org_id=%s AND user_id=%s
                       AND EXISTS (SELECT 1 FROM users u WHERE u.id=incidents.user_id AND u.org_id=incidents.org_id)
                       AND slack_rca_update_due <= NOW()""",
                    (_FOLLOW_UP_LIMIT, incident_id, org, user_id))
        row = cur.fetchone()
        if not row:
            return
        *first, state, touched, report = row
        state = dict(state)
        pending = dict(state.pop("pending", {}))
        # The report of this update: the one an earlier attempt set out to post, else
        # the incident's as it is now.
        report = pending.get("report") or report
        reply_ts = retry_delay = None
        try:
            data = _get_incident_data(incident_id, user_id)
            if not data:
                raise ValueError("Incident unavailable for Slack RCA update")
            if touched and data["aurora_status"] in _INVESTIGATING:
                # Another follow-up is writing the report again: its report is the one to judge.
                retry_delay = _FOLLOW_UP_WAIT
            else:
                reply_ts = _post_update(org, user_id, dict(data, aurora_summary=report), first, state, pending,
                                        time.time())
        except Exception as error:
            retry_delay = _after_failed_update(incident_id, error, pending)
        if reply_ts:
            state.update(count=state.get("count", 0) + 1, ts=reply_ts)
        if retry_delay is not None:
            state["pending"] = pending
        # A report written while this attempt ran was not queued, since this one was
        # still due: when the report is no longer the one read here, it is due again.
        cur.execute("""UPDATE incidents SET slack_rca_update=%s,
                       slack_rca_posted_summary=COALESCE(%s, slack_rca_posted_summary),
                       slack_rca_update_due=CASE
                           WHEN %s THEN clock_timestamp() + %s * interval '1 second'
                           WHEN %s AND aurora_summary IS DISTINCT FROM %s
                               THEN clock_timestamp() + %s * interval '1 second' END
                       WHERE id=%s AND org_id=%s""",
                    (json.dumps(state) if state else None, report if reply_ts else None,
                     retry_delay is not None, retry_delay or 0,
                     report is not None, report, _UPDATE_BATCH_SECONDS, incident_id, org))
        conn.commit()
