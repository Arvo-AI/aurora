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
INCIDENTIO_APP = "A01DEGPUHHC"
OPENING_POST = "1000.500000"


def _answer(payload, status=200, headers=None):
    response = Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response.headers.update(headers or {})
    return response


@pytest.fixture
def slack(monkeypatch):
    """Slack behind the real client: one incident channel that incident.io opened with
    a post, and what Aurora posted and pinned there."""
    state = SimpleNamespace(
        member=True, posts=[], pins=[], lose_response=False, pin_error=None, info_answer=None,
        parent_gone=False, deleted=[], pages=None, page_reads=[], limited_page=None,
        opening=[{"ts": "1003.000000", "text": "on it", "user": "U1"},
                 {"ts": "1001.000000", "app_id": INCIDENTIO_APP, "thread_ts": OPENING_POST},
                 {"ts": OPENING_POST, "app_id": INCIDENTIO_APP},
                 {"ts": "1000.100000", "subtype": "channel_join", "user": "U1"}],
        kept=[])

    def post(url, headers=None, json=None, timeout=None):
        if url.endswith("/pins.add"):
            if state.pin_error:
                return _answer({"ok": False, "error": state.pin_error})
            state.pins.append((json["channel"], json["timestamp"]))
            return _answer({"ok": True})
        if url.endswith("/chat.delete"):
            state.deleted.append(json["ts"])
            return _answer({"ok": True})
        assert url.endswith("/chat.postMessage")
        state.posts.append(json)
        message = {"ts": f"2000.00000{len(state.posts)}", "metadata": json.get("metadata")}
        if json.get("thread_ts") and not state.parent_gone:
            message["thread_ts"] = json["thread_ts"]
        state.kept.append(message)
        if state.lose_response:
            state.lose_response = False
            raise ReadTimeout("Slack kept the post; its response never arrived")
        return _answer({"ok": True, "ts": message["ts"], "message": message})

    def get(url, headers=None, params=None, timeout=None):
        if url.endswith("/conversations.info"):
            if state.info_answer is not None:
                return state.info_answer
            return _answer({"ok": True, "channel": {"id": params["channel"], "is_member": state.member,
                                                    "created": 1000}})
        if url.endswith("/users.conversations"):
            return _answer({"ok": True, "channels": []})
        if url.endswith("/conversations.replies"):
            return _answer({"ok": True, "messages": [{"ts": params["ts"]}] + [
                m for m in state.kept if m.get("thread_ts") == params["ts"]]})
        assert url.endswith("/conversations.history")
        if "latest" in params:  # the channel's opening minutes
            assert float(params["oldest"]) == 1000
            if state.pages is None:
                return _answer({"ok": True, "messages": state.opening})
            page = int(params.get("cursor", 0))
            state.page_reads.append(page)
            if page == state.limited_page:
                state.limited_page = None
                return _answer({}, status=429, headers={"Retry-After": "60"})
            more = page + 1 < len(state.pages)
            return _answer({"ok": True, "messages": state.pages[page], "has_more": more,
                            "response_metadata": {"next_cursor": str(page + 1) if more else ""}})
        return _answer({"ok": True, "messages": [m for m in state.kept if "thread_ts" not in m]})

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
    # What the workspace set on the Slack manage page; everything else is at its default.
    settings = {}
    for module in (worker, incident_channel):
        monkeypatch.setattr(module.db_pool, "get_admin_connection", lambda: conn)
        monkeypatch.setattr(module, "set_rls_context", lambda *args, **kwargs: "org")
    monkeypatch.setattr(worker, "get_org_preference",
                        lambda org, key, default=None, **kwargs: settings.get(key, default))
    monkeypatch.setattr(worker, "get_credentials_from_db", lambda *args: {"access_token": "t", "team_id": "T"})
    monkeypatch.setattr(worker, "get_redis_client", lambda: None)
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda *args: data)
    # Long after the webhook: the three-minute search for an alert post is over.
    monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: 5000))
    return SimpleNamespace(data=data, cur=cur, settings=settings)


def _deliver(incident, attempts=0, errors=0, target=None):
    incident.cur.fetchone.side_effect = [(True,), (attempts, errors, target)]
    incident.cur.fetchall.return_value = []
    worker._deliver_source_reply("user", incident.data["incident_id"])
    reply, target_json, failures, delay, _, _ = incident.cur.execute.call_args.args[1]
    return reply, json.loads(target_json) if target_json else None, failures, delay


# --- the RCA --------------------------------------------------------------------------

def test_rca_replies_under_the_post_incidentio_opened_the_channel_with_and_is_pinned(incident, slack):
    reply, _, errors, delay = _deliver(incident)
    [post] = slack.posts
    assert post["channel"] == CHANNEL
    assert post["thread_ts"] == OPENING_POST
    assert "The feed lost its upstream connection." in json.dumps(post["blocks"])
    assert slack.pins == [(CHANNEL, reply)]
    assert (errors, delay) == (0, None)


def test_with_reply_in_thread_off_the_rca_is_its_own_pinned_message(incident, slack):
    incident.settings["slack_rca_reply_in_thread"] = False
    reply, _, _, _ = _deliver(incident)
    [post] = slack.posts
    assert post["channel"] == CHANNEL
    assert "thread_ts" not in post
    assert slack.pins == [(CHANNEL, reply)]


def test_channel_without_an_incidentio_post_still_gets_the_rca_as_a_message(incident, slack):
    slack.opening = [m for m in slack.opening if m.get("app_id") != INCIDENTIO_APP]
    reply, _, _, _ = _deliver(incident)
    assert "thread_ts" not in slack.posts[0]
    assert slack.pins == [(CHANNEL, reply)]


def test_opening_post_gone_between_lookup_and_send_leaves_the_rca_as_a_pinned_message(incident, slack):
    slack.parent_gone = True  # Slack then places the reply in the channel
    reply, target, errors, delay = _deliver(incident)
    assert reply == "2000.000001"
    assert slack.deleted == []
    assert slack.pins == [(CHANNEL, reply)]
    assert target["in_channel"] is True
    assert (errors, delay) == (0, None)


class _Cache(dict):
    def setex(self, key, seconds, value):
        self[key] = value

    def delete(self, key):
        self.pop(key, None)


def test_rate_limit_on_a_later_history_page_carries_on_from_that_page(incident, slack, monkeypatch):
    # Slack answers newest first: the opening post is on the last page of a busy channel.
    slack.pages = [[{"ts": "1500.000000", "user": "U1"}], [{"ts": OPENING_POST, "app_id": INCIDENTIO_APP}]]
    slack.limited_page = 1
    cache = _Cache()
    monkeypatch.setattr(worker, "get_redis_client", lambda: cache)
    reply, target, errors, delay = _deliver(incident)
    assert (reply, errors, delay) == (None, 1, 60)
    reply, _, _, _ = _deliver(incident, attempts=1, errors=1, target=target)
    assert slack.page_reads == [0, 1, 1]
    assert slack.posts[0]["thread_ts"] == OPENING_POST
    assert reply == "2000.000001"


def test_without_the_pin_scope_the_rca_is_still_delivered(incident, slack):
    slack.pin_error = "missing_scope"
    reply, _, errors, delay = _deliver(incident)
    assert reply == "2000.000001"
    assert (errors, delay) == (0, None)


@pytest.mark.parametrize("in_thread", [True, False])
def test_lost_response_is_not_posted_twice_and_is_pinned_on_the_retry(incident, slack, in_thread):
    incident.settings["slack_rca_reply_in_thread"] = in_thread
    slack.lose_response = True
    reply, target, errors, delay = _deliver(incident)
    assert (reply, errors, delay) == (None, 1, 30)
    assert slack.pins == []
    reply, _, _, _ = _deliver(incident, attempts=1, errors=1, target=target)
    assert reply == "2000.000001"
    assert len(slack.posts) == 1
    assert slack.pins == [(CHANNEL, "2000.000001")]


def test_channel_aurora_is_not_in_yet_is_looked_at_again_a_minute_later(incident, slack):
    slack.member = False
    reply, target, errors, delay = _deliver(incident)
    assert (reply, target, errors) == (None, None, 0)
    assert delay == 60
    assert slack.posts == []


def test_rate_limited_membership_lookup_is_retried_not_read_as_not_invited(incident, slack):
    slack.info_answer = _answer({}, status=429, headers={"Retry-After": "90"})
    reply, _, errors, delay = _deliver(incident)
    assert (reply, errors, delay) == (None, 1, 90)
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


def test_reply_in_thread_off_also_holds_for_an_alert_in_a_shared_channel(incident, slack, monkeypatch):
    incident.data["source_type"] = "sentry"
    incident.settings["slack_rca_reply_in_thread"] = False
    monkeypatch.setattr(worker, "_find_target",
                        lambda *args: {"team": "T", "channel": "C0ALERTS", "ts": "1000.000100"})
    reply, _, _, _ = _deliver(incident)
    [post] = slack.posts
    assert reply == "2000.000001"
    assert post["channel"] == "C0ALERTS"
    assert "thread_ts" not in post
    assert slack.pins == []  # a shared channel's pins are not Aurora's to fill


# --- "Aurora is investigating" ---------------------------------------------------------

def _announce(incident, mark=None, row=True):
    incident.cur.fetchone.side_effect = [(True,), (mark,) if row else None]
    again = worker._post_started_notice("user", incident.data["incident_id"])
    marks = [call.args[1][0] for call in incident.cur.execute.call_args_list
             if call.args[0].startswith("UPDATE incidents SET slack_started_ts")]
    return again, marks


def test_no_notice_unless_the_workspace_turned_announcements_on(incident, slack):
    incident.data["aurora_status"] = "running"
    assert worker._post_started_notice("user", incident.data["incident_id"]) is False
    assert slack.posts == []


def test_notice_waits_for_the_invitation_then_posts_in_the_channel(incident, slack):
    incident.settings["slack_incident_channel_announcements"] = True
    incident.data["aurora_status"] = "running"
    slack.member = False
    again, _ = _announce(incident)
    assert again is True
    assert slack.posts == []

    slack.member = True
    again, marks = _announce(incident)
    assert again is False
    [post] = slack.posts
    assert post["channel"] == CHANNEL
    assert "thread_ts" not in post
    assert "Aurora is investigating" in post["text"]
    assert "Odds feed down" in post["text"]
    assert "pinned" not in post["text"]
    assert marks[-1] == "2000.000001"


def test_notice_slack_kept_after_a_lost_response_is_not_posted_again(incident, slack):
    incident.settings["slack_incident_channel_announcements"] = True
    incident.data["aurora_status"] = "running"
    slack.lose_response = True
    again, marks = _announce(incident)
    assert again is True
    assert marks == ["pending:5000.000000"]

    again, marks = _announce(incident, mark="pending:5000.000000")
    assert again is False
    assert len(slack.posts) == 1
    assert marks[-1] == "2000.000001"


def test_no_notice_once_one_was_posted_or_the_rca_is_done(incident, slack):
    incident.settings["slack_incident_channel_announcements"] = True
    assert _announce(incident, mark="1900.000001")[0] is False
    assert _announce(incident, row=False)[0] is False  # complete, or the RCA is already in Slack
    assert slack.posts == []


def test_invitation_after_the_fact_delivers_the_finished_rca_and_announces_a_running_one(incident, monkeypatch):
    finished, running, late = uuid4(), uuid4(), uuid4()
    # First the incidents with no channel on record, then those of the channel joined.
    incident.cur.fetchall.side_effect = [[("owner", late)], [("owner", finished, True), ("owner", running, False)]]
    resolved, delivered, announced = [], [], []
    monkeypatch.setattr(incident_channel, "resolve", lambda owner, data: resolved.append(owner))
    monkeypatch.setattr(worker, "queue_source_reply",
                        lambda owner, incident_id, again=False: delivered.append((incident_id, again)))
    monkeypatch.setattr(worker, "queue_started_notice", lambda owner, incident_id: announced.append(incident_id))
    worker._bot_joined_channel("user", CHANNEL)
    assert resolved == ["owner"]
    assert delivered == [(str(finished), True)]
    assert announced == [str(running)]


def test_invitation_stops_asking_incidentio_at_the_incident_whose_channel_it_is(incident, monkeypatch):
    other, match, never_asked = uuid4(), uuid4(), uuid4()
    incident.cur.fetchall.side_effect = [[("owner", other), ("owner", match), ("owner", never_asked)], []]
    asked = []
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda incident_id, owner: {"incident_id": incident_id})
    monkeypatch.setattr(incident_channel, "resolve", lambda owner, data: (
        asked.append(data["incident_id"]), CHANNEL if data["incident_id"] == str(match) else "C0OTHER")[1])
    worker._bot_joined_channel("user", CHANNEL)
    assert asked == [str(other), str(match)]
