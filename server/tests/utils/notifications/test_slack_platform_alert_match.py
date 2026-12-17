"""Cloud Monitoring and Vercel: their own Slack post for an alert is found by the alert's id in its link.

The posts have the shape the two Slack apps really send.
"""
from unittest.mock import Mock

import pytest

from utils.notifications.slack_alert_match import find_source_thread

TEAM = "T1"
WHEN = 1797523934.0
GOOGLE_LINK = "https://console.cloud.google.com/monitoring/alerting/alerts/{id}?channelType={to}&{amp}project=acme-prod"
VERCEL_LINK = ("https://www.vercel.com/acme/web/observability/alerts/{id}"
               "?groupId=ag_1&{amp}alertType=custom_alert&{amp}utm_source={to}")


def _google(alert_id, ts, state="open", **extra):
    link = GOOGLE_LINK.format(id=alert_id, to="slack", amp="amp;")
    return {"ts": ts, "subtype": "bot_message", "app_id": "A03EA2WU3", "text": f"*<{link}|API errors>*", "blocks": [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*<{link}|API errors>*"}},
        {"type": "context", "elements": [
            {"type": "image", "image_url": f"https://www.gstatic.com/cloud-monitoring/incident_{state}.png",
             "alt_text": "Alert status"},
            {"type": "plain_text", "text": f"Alert {state}"}]}], **extra}


def _vercel(alert_id, ts, **extra):
    link = VERCEL_LINK.format(id=alert_id, to="slack", amp="amp;")
    return {"ts": ts, "app_id": "A024HTHQZ47", "team": TEAM, "bot_profile": {"app_id": "A024HTHQZ47", "team_id": TEAM},
            "text": "Alerts Triggered on web",
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": f"<{link}|*Traffic spike*>"}}], **extra}


CASES = {
    "gcpmonitoring": (_google, GOOGLE_LINK, "0.abc123", "0.abc124"),
    "vercel": (_vercel, VERCEL_LINK, "al_1f-2", "al_1f-3"),
}


def _find(source, channels, preferred=None, alert_id=None):
    _, link, own_id, _ = CASES[source]
    data = {"source_type": source, "alert_title": "Anything", "created_at": WHEN, "alert_metadata": {
        "incidentUrl": link.format(id=alert_id or own_id, to="webhook", amp="")}}
    client = Mock()
    client._make_request.side_effect = lambda method, path, params, **kw: {"messages": channels[params["channel"]]}
    return find_source_thread(client, list(channels), TEAM, data, preferred_channel=preferred)


@pytest.mark.parametrize("source", CASES)
def test_reply_goes_under_the_post_that_links_to_this_alert(source):
    post, _, own, other = CASES[source]
    assert _find(source, {"C1": [post(other, "1797523930.000100"), post(own, "1797523934.000200")]}) == (
        "C1", "1797523934.000200")


@pytest.mark.parametrize("source", CASES)
def test_no_post_for_this_alert_means_no_reply(source):
    post, _, _, other = CASES[source]
    assert _find(source, {"C1": [post(other, "1797523934.000200")]}) is None


@pytest.mark.parametrize("source", CASES)
def test_the_same_link_from_another_app_or_inside_a_thread_is_not_the_post(source):
    post, _, own, _ = CASES[source]
    person = {"ts": "1797523935.000100", "user": "U1", "text": post(own, "1")["blocks"][0]["text"]["text"]}
    follow_up = post(own, "1797523940.000100", thread_ts="1797523934.000200")
    assert _find(source, {"C1": [person, follow_up]}) is None


@pytest.mark.parametrize("source", CASES)
def test_an_alert_posted_in_two_channels_is_answered_in_the_incidents_channel(source):
    post, _, own, _ = CASES[source]
    channels = {"C1": [post(own, "1797523934.000100")], "C2": [post(own, "1797523934.000200")]}
    assert _find(source, channels, preferred="C2") == ("C2", "1797523934.000200")
    assert _find(source, channels) is None


def test_cloud_monitoring_closing_post_is_never_the_target():
    """An alert can close within the window: its second post carries the same link."""
    opened, closed = _google("0.abc123", "1797523934.000200"), _google("0.abc123", "1797523990.000100", "closed")
    assert _find("gcpmonitoring", {"C1": [closed, opened]}) == ("C1", "1797523934.000200")
    assert _find("gcpmonitoring", {"C1": [closed]}) is None


@pytest.mark.parametrize("source", CASES)
def test_an_incident_without_a_link_gets_no_reply(source):
    post, _, own, _ = CASES[source]
    data = {"source_type": source, "alert_title": "Anything", "created_at": WHEN, "alert_metadata": {}}
    client = Mock()
    client._make_request.return_value = {"messages": [post(own, "1797523934.000200")]}
    assert find_source_thread(client, ["C1"], TEAM, data) is None
