"""Say so when Aurora can no longer run its checks.

Everything else in detection memory is silent, and that is the problem this
module exists for: if Aurora's access expires, every check errors, nothing
fires, and the quiet looks like health. So this is the one message about
background work Aurora sends on its own. One message per outage, to the person
who connected Slack.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple

from services.detection import STATE_RETIRED, STATUS_ERROR

logger = logging.getLogger(__name__)

# A provider counts as unreachable when every check against it has errored this
# many times in a row. One check erroring is a bad command, not lost access.
BLIND_AFTER_CONSECUTIVE_ERRORS = 3
_DETAIL_MAX_CHARS = 300
# How long a claim may sit unsent before another worker may take it over.
PENDING_CLAIM_SECONDS = 900


def providers_gone_blind(cursor, org_id: str) -> List[Tuple[str, int, str]]:
    """[(provider, checks, latest error detail)] with no open alert yet."""
    cursor.execute(
        """SELECT c.provider, COUNT(*),
                  (SELECT r.detail FROM detection_check_runs r
                   JOIN detection_checks c2 ON c2.id = r.check_id
                   WHERE c2.org_id = %s AND c2.provider = c.provider AND r.status = %s
                   ORDER BY r.created_at DESC LIMIT 1)
           FROM detection_checks c
           WHERE c.org_id = %s AND c.state <> %s
           GROUP BY c.provider
           HAVING MIN(c.consecutive_errors) >= %s
              AND NOT EXISTS (
                  SELECT 1 FROM detection_access_alerts a
                  WHERE a.org_id = %s AND a.provider = c.provider AND a.resolved_at IS NULL
                    AND (a.delivered OR a.alerted_at > NOW() - %s * INTERVAL '1 second')
              )""",
        (org_id, STATUS_ERROR, org_id, STATE_RETIRED, BLIND_AFTER_CONSECUTIVE_ERRORS, org_id,
         PENDING_CLAIM_SECONDS),
    )
    return [(row[0], row[1], row[2] or "") for row in cursor.fetchall()]


def open_alert(cursor, org_id: str, provider: str, detail: str) -> Optional[str]:
    """Claim the right to send the message. Returns the claim, or None when another worker has it.

    The claim is pending until mark_delivered. A pending claim expires: if the
    worker dies between claiming and sending, a later pass takes the claim over
    instead of the outage going unannounced. If it dies after Slack accepted
    the message but before marking it, the message is sent once more; a second
    notice was judged better than none.

    mark_delivered and release_alert take the claim back, so a worker that was
    paused past the expiry cannot touch the claim of the worker that took over.
    """
    cursor.execute(
        """INSERT INTO detection_access_alerts (org_id, provider, detail)
           VALUES (%s, %s, %s)
           ON CONFLICT (org_id, provider) WHERE resolved_at IS NULL
           DO UPDATE SET alerted_at = NOW(), detail = EXCLUDED.detail
           WHERE NOT detection_access_alerts.delivered
             AND detection_access_alerts.alerted_at <= NOW() - %s * INTERVAL '1 second'
           RETURNING alerted_at""",
        (org_id, provider, detail[:_DETAIL_MAX_CHARS], PENDING_CLAIM_SECONDS),
    )
    row = cursor.fetchone()
    return row[0].isoformat() if row else None


def mark_delivered(cursor, org_id: str, provider: str, claim: str) -> None:
    cursor.execute(
        "UPDATE detection_access_alerts SET delivered = TRUE "
        "WHERE org_id = %s AND provider = %s AND resolved_at IS NULL "
        "AND alerted_at = %s::timestamptz",
        (org_id, provider, claim),
    )


def release_alert(cursor, org_id: str, provider: str, claim: str) -> None:
    """Give up a claim whose message did not go out, so a later pass sends it.

    Without this, one failed send would silence the notice for the whole outage.
    """
    cursor.execute(
        "DELETE FROM detection_access_alerts "
        "WHERE org_id = %s AND provider = %s AND resolved_at IS NULL "
        "AND NOT delivered AND alerted_at = %s::timestamptz",
        (org_id, provider, claim),
    )


def resolve_recovered(cursor, org_id: str) -> int:
    """Close alerts for providers where a check is running again."""
    cursor.execute(
        """UPDATE detection_access_alerts a SET resolved_at = NOW()
           WHERE a.org_id = %s AND a.resolved_at IS NULL
             AND EXISTS (
                 SELECT 1 FROM detection_checks c
                 WHERE c.org_id = a.org_id AND c.provider = a.provider
                   AND c.state <> %s AND c.consecutive_errors = 0 AND c.run_count > 0
             )""",
        (org_id, STATE_RETIRED),
    )
    return cursor.rowcount


def resolve(cursor, org_id: str, provider: str) -> None:
    """Close the alert of one provider that is reached again."""
    cursor.execute(
        "UPDATE detection_access_alerts SET resolved_at = NOW() "
        "WHERE org_id = %s AND provider = %s AND resolved_at IS NULL",
        (org_id, provider),
    )


def announce(cursor, conn, user_id: str, org_id: str, provider: str, checks: int, detail: str,
             key: str = "") -> bool:
    """Tell the installer, once per outage, that *provider* cannot be reached. Whether this call told them.

    Claims first and commits, so two workers never both send the message. A
    message that did not go out (no Slack, a failed send) gives the claim back,
    and a later call sends it. *key*: the name the outage is kept under when it
    is not these checks' own (a monitor's checks keep theirs apart, so neither
    kind closes or holds back the other's notice).
    """
    key = key or provider
    claim = open_alert(cursor, org_id, key, detail)
    conn.commit()
    if not claim:
        return False
    told = bool(tell_installer(user_id, provider, checks, detail))
    if told:
        mark_delivered(cursor, org_id, key, claim)
    else:
        release_alert(cursor, org_id, key, claim)
    conn.commit()
    return told


def blind_message(provider: str, checks: int, detail: str) -> str:
    from services.detection.attention import slack_text

    provider, detail = slack_text(provider), slack_text(detail)
    lines = [
        "I can't reach *%s* any more, so the %d check%s I run there %s stopped working."
        % (provider, checks, "" if checks == 1 else "s", "has" if checks == 1 else "have"),
        "Until this is fixed I won't notice problems there. Quiet from me does not mean healthy.",
    ]
    if detail:
        lines.append("Last error: %s" % detail[:_DETAIL_MAX_CHARS])
    lines.append("Reconnecting %s in Aurora's connectors should fix it." % provider)
    return "\n".join(lines)


def tell_installer(user_id: str, provider: str, checks: int, detail: str) -> Optional[str]:
    """Tell whoever connected Slack that Aurora lost access. Returns the Slack id, or None."""
    return message_installer(user_id, blind_message(provider, checks, detail))


def message_slack_user(user_id: str, slack_id: str, text: str) -> Optional[Dict[str, Any]]:
    """Send one person a Slack direct message with the org's bot. Slack's answer, or None.

    *user_id* is any user of the org. Aurora's one way of messaging a person on
    Slack: the installer here, a monitor's maker in utils/notifications/monitor_notice.py.
    """
    try:
        from connectors.slack_connector.client import get_slack_client_for_user

        client = get_slack_client_for_user(user_id)
        if not client or not slack_id:
            return None
        return client.send_message(channel=slack_id, text=text) or {}
    except Exception:
        logger.exception("[DetectionAccess] Could not send a Slack direct message")
        return None


def message_installer(user_id: str, text: str) -> Optional[str]:
    """Message whoever connected Slack. Returns the Slack id messaged, or None.

    *user_id* is any user of the org: the Slack bot token and the installer's
    Slack id are stored once per org.
    """
    try:
        from utils.auth.stateless_auth import get_credentials_from_db

        installer = (get_credentials_from_db(user_id, "slack") or {}).get("user_id")
    except Exception:
        logger.exception("[DetectionAccess] Could not read the Slack installer")
        return None
    if installer and message_slack_user(user_id, installer, text) is not None:
        return installer
    return None
