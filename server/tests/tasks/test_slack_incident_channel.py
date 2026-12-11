"""The RCA of an incident.io incident goes in the incident's own Slack channel."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from requests import ReadTimeout, Response

from tasks import slack_source_reply as worker
from utils.notifications import dispatcher, incident_channel

CHANNEL = "C0INCIDENT"


def _answer(payload):
    response = Response()
    response.status_code = 200
    response._content = json.dumps(payload).encode()
    return response


@pytest.fixture
def slack(monkeypatch):
    """Slack behind the real client: one incident channel, and what was posted and pinned."""
    state = SimpleNamespace(member=True, posts=[], pins=[], history=[], history_reads=0,
                            lose_response=False, pin_error=None, bot_channels=[])

    def post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pins.add"):
            if state.pin_error:
                return _answer({"ok": False, "error": state.pin_error})
            state.pins.append((json["channel"], json["timestamp"]))
            return _answer({"ok": True})
        assert url.endswith("/chat.postMessage")
        state.posts.append(json)
        message = {"ts": f"2000.00000{len(state.posts)}", "metadata": json.get("metadata")}
        state.history.append(message)
        if state.lose_response:
            state.lose_response = False
            raise ReadTimeout("Slack kept the post; its response never arrived")
        return _answer({"ok": True, "ts": message["ts"], "message": message})

    def get(url, headers=None, params=None, timeout=None):
        if url.endswith("/conversations.info"):
            return _answer({"ok": True, "channel": {"id": params["channel"], "is_member": state.member}})
        if url.endswith("/users.conversations"):
            return _answer({"ok": True, "channels": state.bot_channels})
        assert url.endswith("/conversations.history")
        state.history_reads += 1
        return _answer({"ok": True, "messages": state.history})

    monkeypatch.setattr("connectors.slack_connector.client.requests.post", post)
    monkeypatch.setattr("connectors.slack_connector.client.requests.get", get)
    return state


@pytest.fixture
def incident(monkeypatch):
    data = {"incident_id": str(uuid4()), "user_id": "user", "created_at": 1000, "source_type": "incidentio",
            "alert_title": "Odds feed down", "aurora_status": "complete",
            "aurora_summary": "The feed lost its upstream connection.",
            "alert_metadata": {"incidentId": "01INC", "event_type": "public_incident.incident_created_v2"},
            "slack_incident_channel": CHANNEL}
    conn = MagicMock()
    conn.__enter__.return_value = conn
    cur = conn.cursor.return_value.__enter__.return_value
    cur.rowcount = 1
    for module in (worker, incident_channel):
        monkeypatch.setattr(module.db_pool, "get_admin_connection", lambda: conn)
        monkeypatch.setattr(module, "set_rls_context", lambda *args, **kwargs: "org")
    monkeypatch.setattr(worker, "get_org_preference", lambda *args, **kwargs: True)
    monkeypatch.setattr(worker, "get_credentials_from_db", lambda *args: {"access_token": "t", "team_id": "T"})
    monkeypatch.setattr(worker, "get_redis_client", lambda: None)
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda *args: data)
    monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: 5000))
    return SimpleNamespace(data=data, cur=cur)


def _deliver(incident, attempts=0, errors=0, target=None):
    incident.cur.fetchone.side_effect = [(True,), (attempts, errors, target)]
    incident.cur.fetchall.return_value = []
    worker._deliver_source_reply("user", incident.data["incident_id"])
    reply, target_json, failures, delay, _, _ = incident.cur.execute.call_args.args[1]
    return reply, json.loads(target_json) if target_json else None, failures, delay


def test_rca_is_a_pinned_channel_message_not_a_thread_reply(incident, slack):
    reply, target, _, delay = _deliver(incident)
    [post] = slack.posts
    assert post["channel"] == CHANNEL
    assert "thread_ts" not in post
    assert "The feed lost its upstream connection." in json.dumps(post["blocks"])
    assert slack.pins == [(CHANNEL, reply)]
    assert delay is None
    assert target["in_channel"] is True


def test_without_the_pin_scope_the_rca_is_still_delivered(incident, slack):
    slack.pin_error = "missing_scope"
    reply, _, errors, delay = _deliver(incident)
    assert reply == "2000.000001"
    assert errors == 0
    assert delay is None


def test_lost_response_is_not_posted_twice_and_is_pinned_on_the_retry(incident, slack):
    slack.lose_response = True
    reply, target, errors, delay = _deliver(incident)
    assert reply is None
    assert errors == 1
    assert delay == 30
    assert slack.pins == []
    reply, _, _, _ = _deliver(incident, attempts=1, errors=1, target=target)
    assert reply == "2000.000001"
    assert len(slack.posts) == 1
    assert slack.pins == [(CHANNEL, "2000.000001")]


def test_channel_aurora_is_not_in_gets_nothing_and_the_alert_thread_search_runs(incident, slack):
    slack.member = False
    reply, target, _, _ = _deliver(incident)
    assert reply is None
    assert target is None
    assert slack.posts == []


def test_channel_missing_from_the_webhook_is_read_from_incidentio_and_remembered(incident, slack, monkeypatch):
    incident.data["slack_incident_channel"] = None
    asked = []

    def from_incidentio(user_id, meta):
        asked.append(meta["incidentId"])
        return CHANNEL

    monkeypatch.setattr(incident_channel, "_from_incidentio", from_incidentio)
    reply, _, _, _ = _deliver(incident)
    assert asked == ["01INC"]
    assert reply
    assert slack.posts[0]["channel"] == CHANNEL
    saved = [call.args[1] for call in incident.cur.execute.call_args_list
             if "slack_incident_channel=%s" in call.args[0] and call.args[0].startswith("UPDATE")]
    assert saved == [(CHANNEL, incident.data["incident_id"], "org")]


# --- "Aurora is investigating" ---------------------------------------------------------

def test_started_notice_waits_for_the_invitation_then_posts_once(incident, slack):
    incident.data["aurora_status"] = "running"
    slack.member = False
    assert worker._post_started_notice("user", incident.data["incident_id"]) is True
    assert slack.posts == []

    slack.member = True
    assert worker._post_started_notice("user", incident.data["incident_id"]) is False
    [post] = slack.posts
    assert post["channel"] == CHANNEL
    assert "thread_ts" not in post
    assert "Aurora is investigating" in post["text"]
    assert "Odds feed down" in post["text"]

    incident.cur.rowcount = 0  # the row is already claimed
    assert worker._post_started_notice("user", incident.data["incident_id"]) is False
    assert len(slack.posts) == 1


def test_no_started_notice_once_the_rca_is_complete_or_replies_are_off(incident, slack, monkeypatch):
    assert worker._post_started_notice("user", incident.data["incident_id"]) is False
    incident.data["aurora_status"] = "running"
    monkeypatch.setattr(worker, "get_org_preference",
                        lambda org, key, **kwargs: key != "slack_incidentio_rca_replies")
    assert worker._post_started_notice("user", incident.data["incident_id"]) is False
    assert slack.posts == []


def test_invitation_after_the_fact_delivers_the_finished_rca_and_announces_a_running_one(incident, monkeypatch):
    finished, running = uuid4(), uuid4()
    incident.cur.fetchall.return_value = [("owner", finished, True), ("owner", running, False)]
    delivered, announced = [], []
    monkeypatch.setattr(worker, "queue_source_reply",
                        lambda owner, incident_id, again=False: delivered.append((incident_id, again)))
    monkeypatch.setattr(worker, "queue_started_notice", lambda owner, incident_id: announced.append(incident_id))
    worker._bot_joined_channel("user", CHANNEL)
    assert delivered == [(str(finished), True)]
    assert announced == [str(running)]
