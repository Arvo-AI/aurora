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


def _after(message, params):
    """Slack leaves out what was posted at or before `oldest`."""
    return float(message["ts"]) > float(params.get("oldest", 0))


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
                m for m in state.kept if m.get("thread_ts") == params["ts"] and _after(m, params)]})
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
        return _answer({"ok": True, "messages": [m for m in state.kept if "thread_ts" not in m and _after(m, params)]})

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
    # Long after the webhook: the three-minute search for an alert post is over. Just
    # before Slack stamps what Aurora posts (2000.00000n), as a real send would be.
    monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: 2000))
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
    # The lookup got a page further: a continuation, not one of the delivery's errors.
    assert (reply, errors, delay) == (None, 0, 60)
    reply, _, _, _ = _deliver(incident, attempts=1, target=target)
    assert slack.page_reads == [0, 1, 1]
    assert slack.posts[0]["thread_ts"] == OPENING_POST
    assert reply == "2000.000001"


def test_rate_limits_that_keep_advancing_the_lookup_never_exhaust_the_delivery(incident, slack, monkeypatch):
    # One history call a minute and more pages than the delivery has errors to spend.
    pages = [[{"ts": f"1{i:03d}.000000", "user": "U1"}] for i in range(1, 8)]
    slack.pages = pages + [[{"ts": OPENING_POST, "app_id": INCIDENTIO_APP}]]
    cache = _Cache()
    monkeypatch.setattr(worker, "get_redis_client", lambda: cache)
    target, attempts, reply = None, 0, None
    while reply is None:
        # Each attempt reads one page and is limited on the next.
        slack.limited_page = (slack.page_reads[-1] if slack.page_reads else 0) + 1
        reply, target, errors, delay = _deliver(incident, attempts=attempts, target=target)
        attempts += 1
        assert errors == 0
        assert reply or delay == 60
    assert slack.posts[0]["thread_ts"] == OPENING_POST


def test_rate_limit_without_a_place_to_keep_the_cursor_counts_as_an_error(incident, slack):
    # No cache: the next attempt starts over, so this attempt made no progress.
    slack.pages = [[{"ts": "1500.000000", "user": "U1"}], [{"ts": OPENING_POST, "app_id": INCIDENTIO_APP}]]
    slack.limited_page = 1
    reply, _, errors, delay = _deliver(incident)
    assert (reply, errors, delay) == (None, 1, 60)


def test_no_opening_post_yet_is_read_again_until_the_opening_minutes_are_over(slack, monkeypatch):
    client = worker.SlackClient("t", retry_rate_limits=False)
    info = {"id": CHANNEL, "created": 1000}
    cache = _Cache()
    posted = [m for m in slack.opening if m.get("app_id") == INCIDENTIO_APP]
    slack.opening = [m for m in slack.opening if m.get("app_id") != INCIDENTIO_APP]
    monkeypatch.setattr(incident_channel, "time", SimpleNamespace(time=lambda: 1300))
    assert incident_channel.incidentio_post(client, info, cache=cache) is None
    assert cache == {}  # not an answer yet

    slack.opening += posted  # incident.io posts a little later
    assert incident_channel.incidentio_post(client, info, cache=cache) == OPENING_POST


def test_no_opening_post_once_the_opening_minutes_are_over_is_final(slack, monkeypatch):
    client = worker.SlackClient("t", retry_rate_limits=False)
    cache = _Cache()
    slack.opening = [m for m in slack.opening if m.get("app_id") != INCIDENTIO_APP]
    monkeypatch.setattr(incident_channel, "time", SimpleNamespace(time=lambda: 2000))
    assert incident_channel.incidentio_post(client, {"id": CHANNEL, "created": 1000}, cache=cache) is None
    assert [json.loads(v) for v in cache.values()] == [{"done": True, "post": None}]


@pytest.mark.parametrize("in_thread", [True, False])
def test_with_pinning_off_the_rca_is_posted_and_not_pinned(incident, slack, in_thread):
    incident.settings[incident_channel.REPLY_IN_THREAD] = in_thread
    incident.settings[incident_channel.PIN] = False
    reply, _, errors, delay = _deliver(incident)
    assert reply == "2000.000001"
    assert ("thread_ts" in slack.posts[0]) is in_thread
    assert slack.pins == []
    assert (errors, delay) == (0, None)


def test_lost_response_then_opening_post_deleted_is_not_posted_twice(incident, slack):
    # Slack placed the reply in the channel (its parent had just gone) and the
    # response never arrived. On the retry the opening post is no longer there.
    slack.parent_gone = True
    slack.lose_response = True
    reply, target, errors, _ = _deliver(incident)
    assert (reply, errors) == (None, 1)
    slack.opening = [m for m in slack.opening if m.get("app_id") != INCIDENTIO_APP]
    reply, target, _, _ = _deliver(incident, attempts=1, errors=1, target=target)
    assert len(slack.posts) == 1
    assert reply == "2000.000001"
    assert slack.pins == [(CHANNEL, reply)]


def test_lost_thread_reply_is_found_after_thread_replies_were_turned_off(incident, slack):
    slack.lose_response = True
    _, target, _, _ = _deliver(incident)
    incident.settings[incident_channel.REPLY_IN_THREAD] = False
    reply, _, _, _ = _deliver(incident, attempts=1, errors=1, target=target)
    assert len(slack.posts) == 1
    assert reply == "2000.000001"


def test_lost_shared_channel_reply_is_found_after_thread_replies_were_turned_off(incident, slack, monkeypatch):
    incident.data["source_type"] = "sentry"
    monkeypatch.setattr(worker, "_find_target",
                        lambda *args: dict(args[-1] or {}) or {"team": "T", "channel": "C0ALERTS", "ts": "1000.000100"})
    slack.lose_response = True
    _, target, errors, _ = _deliver(incident)
    assert errors == 1
    incident.settings[incident_channel.REPLY_IN_THREAD] = False
    reply, _, _, _ = _deliver(incident, attempts=1, errors=1, target=target)
    assert len(slack.posts) == 1
    assert reply == "2000.000001"


SHARED_POST = {"team": "T", "channel": "C0ALERTS", "ts": "1000.000100"}


def _shared_channel(incident, monkeypatch):
    incident.data["source_type"] = "sentry"
    monkeypatch.setattr(worker, "_find_target", lambda *args: dict(args[-1] or SHARED_POST))


def test_shared_channel_retry_follows_thread_replies_turned_back_on(incident, slack, monkeypatch):
    # A message was tried while thread replies were off, and did not reach Slack.
    _shared_channel(incident, monkeypatch)
    target = dict(SHARED_POST, in_channel=True, channel_attempted=True, post_attempted_at=1990)
    reply, saved, _, _ = _deliver(incident, attempts=1, errors=1, target=target)
    [post] = slack.posts
    assert post["thread_ts"] == SHARED_POST["ts"]
    assert reply == "2000.000001"
    assert "in_channel" not in saved


def test_shared_channel_message_slack_kept_is_found_after_thread_replies_were_turned_back_on(
        incident, slack, monkeypatch):
    _shared_channel(incident, monkeypatch)
    incident.settings[incident_channel.REPLY_IN_THREAD] = False
    slack.lose_response = True
    _, target, errors, _ = _deliver(incident)
    assert errors == 1
    incident.settings[incident_channel.REPLY_IN_THREAD] = True
    reply, _, _, _ = _deliver(incident, attempts=1, errors=1, target=target)
    assert len(slack.posts) == 1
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


# incident.io sends this until it has opened the incident's channel.
PLACEHOLDER = "not_created_yet"


@pytest.mark.parametrize("value, expected", [
    (CHANNEL, CHANNEL), ("G0PRIVATE", "G0PRIVATE"),
    (PLACEHOLDER, None), ("", None), (None, None), ("c0lower", None), ("D0DIRECT", None),
    (CHANNEL + "\n", None),
])
def test_only_a_slack_channel_id_counts_as_a_channel(value, expected):
    assert incident_channel.channel_id(value) == expected


def test_placeholder_from_the_webhook_is_not_taken_for_the_channel(incident, slack, monkeypatch):
    incident.data["slack_incident_channel"] = None
    incident.data["alert_metadata"]["slackChannelId"] = PLACEHOLDER
    monkeypatch.setattr(incident_channel, "_from_incidentio", lambda user_id, meta: CHANNEL)
    reply, _, _, _ = _deliver(incident)
    assert reply
    assert slack.posts[0]["channel"] == CHANNEL


def test_placeholder_already_on_record_is_looked_up_again(incident, slack, monkeypatch):
    incident.data["slack_incident_channel"] = PLACEHOLDER
    monkeypatch.setattr(incident_channel, "_from_incidentio", lambda user_id, meta: CHANNEL)
    assert incident_channel.resolve("user", incident.data) == CHANNEL
    saved = [call.args[1] for call in incident.cur.execute.call_args_list
             if call.args[0].startswith("UPDATE incidents SET slack_incident_channel")]
    assert saved == [(CHANNEL, incident.data["incident_id"], "org")]


def test_placeholder_from_incidentio_is_not_remembered(incident, monkeypatch):
    incident.data["slack_incident_channel"] = None
    monkeypatch.setattr(incident_channel, "_from_incidentio", lambda user_id, meta: None)
    assert incident_channel.resolve("user", incident.data) is None
    incident.cur.execute.assert_not_called()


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

def _announce(incident, mark=None, row=True, ended_before_send=False):
    """`ended_before_send`: the investigation ended between the first eligibility
    check and the one just before the send."""
    first = (mark,) if row else None
    incident.cur.fetchone.side_effect = [(True,), first, None if ended_before_send else first]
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
    assert marks == ["pending:2000.000000"]

    again, marks = _announce(incident, mark="pending:2000.000000")
    assert again is False
    assert len(slack.posts) == 1
    assert marks[-1] == "2000.000001"


def test_notice_is_only_for_an_investigation_that_is_going_on(incident, slack):
    incident.settings[incident_channel.ANNOUNCE] = True
    _announce(incident)
    [sql, args] = next(call.args for call in incident.cur.execute.call_args_list
                       if "slack_started_ts FROM incidents" in call.args[0])
    assert "aurora_status IN %s" in sql
    assert "error" not in args[-1]
    assert "complete" not in args[-1]
    assert "running" in args[-1]


@pytest.mark.parametrize("missing", ["incident", "credentials"])
def test_notice_is_tried_again_when_what_it_needs_could_not_be_read(incident, slack, monkeypatch, missing):
    incident.settings[incident_channel.ANNOUNCE] = True
    if missing == "incident":
        monkeypatch.setattr(dispatcher, "_get_incident_data", lambda *args: None)
    else:
        monkeypatch.setattr(worker, "get_credentials_from_db", lambda *args: None)
    assert _announce(incident)[0] is True
    assert slack.posts == []


def test_notice_is_tried_again_when_the_org_could_not_be_read(incident, slack, monkeypatch):
    incident.settings[incident_channel.ANNOUNCE] = True
    monkeypatch.setattr(worker, "set_rls_context", lambda *args, **kwargs: None)
    assert worker._post_started_notice("user", incident.data["incident_id"]) is True
    assert slack.posts == []


def test_no_notice_when_the_investigation_ended_during_the_lookups(incident, slack):
    incident.settings[incident_channel.ANNOUNCE] = True
    again, marks = _announce(incident, ended_before_send=True)  # failed while Slack was asked
    assert again is False
    assert slack.posts == []
    assert marks == []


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


# --- the Slack switches on the manage page --------------------------------------------

SWITCHES = (incident_channel.REPLY_IN_THREAD, incident_channel.PIN, incident_channel.ANNOUNCE)


@pytest.fixture
def prefs(monkeypatch):
    from flask import Flask
    from routes import user_preferences as route

    stored = []

    def store(org_id, key, value, strict=False):
        stored.append((key, value, strict))
        if strict and route_state["fail"]:
            raise RuntimeError("database unavailable")

    route_state = {"fail": False}
    monkeypatch.setattr(route, "store_org_preference", store)
    monkeypatch.setattr(route, "_org_pref_write_denied", lambda *args: None)
    monkeypatch.setattr(route, "get_org_id_from_request", lambda: "org")
    return SimpleNamespace(route=route, app=Flask(__name__), stored=stored, state=route_state)


@pytest.mark.parametrize("key", SWITCHES)
def test_each_switch_is_an_org_setting_refused_unless_true_or_false(prefs, key):
    assert key in prefs.route.ORG_SCOPED_PREFERENCE_KEYS
    with prefs.app.test_request_context(json={"key": key, "value": "false"}):
        _, status = prefs.route.set_user_preferences.__wrapped__("user")
    with prefs.app.test_request_context(json={"preferences": {key: "false"}}):
        _, batch_status = prefs.route.set_batch_preferences.__wrapped__("user")
    assert (status, batch_status) == (400, 400)
    assert prefs.stored == []


@pytest.mark.parametrize("key", SWITCHES)
def test_a_switch_that_could_not_be_saved_is_reported_as_not_saved(prefs, key):
    prefs.state["fail"] = True
    with prefs.app.test_request_context(json={"key": key, "value": False}):
        with pytest.raises(RuntimeError):
            prefs.route.set_user_preferences.__wrapped__("user")
    with prefs.app.test_request_context(json={"preferences": {key: False}}):
        _, status = prefs.route.set_batch_preferences.__wrapped__("user")
    assert status == 500
    assert prefs.stored == [(key, False, True), (key, False, True)]


@pytest.mark.parametrize("key", SWITCHES)
def test_a_switch_that_could_not_be_read_is_not_shown_as_its_default(prefs, key, monkeypatch):
    def read(org_id, key, default=None, strict=False):
        assert strict
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(prefs.route, "get_org_preference", read)
    with prefs.app.test_request_context(query_string={"key": key}):
        with pytest.raises(RuntimeError):
            prefs.route.get_user_preferences.__wrapped__("user")


# --- the channel named by a later incident.io webhook ----------------------------------

UPDATE_FIELDS = {"incident_id": "01INC", "slack_channel_id": CHANNEL, "is_alert": False}


def test_update_webhook_that_names_the_channel_records_it(monkeypatch):
    from routes.incidentio import tasks as incidentio

    cur = MagicMock()
    cur.rowcount = 1
    assert incidentio._record_slack_channel(cur, "org", UPDATE_FIELDS) == "recorded"
    [(sql, args)] = [call.args for call in cur.execute.call_args_list]
    assert sql.lstrip().startswith("UPDATE")
    assert "slack_incident_channel IS NULL" in sql  # a channel on record is never replaced,
    assert args == (CHANNEL, "org", "01INC", incident_channel.CHANNEL_ID_PATTERN)  # a placeholder is


def test_update_webhook_for_a_known_channel_with_no_rca_yet_reads_and_does_not_rewrite():
    from routes.incidentio import tasks as incidentio

    cur = MagicMock()
    cur.rowcount = 0
    cur.fetchone.return_value = (1,)
    assert incidentio._record_slack_channel(cur, "org", UPDATE_FIELDS) == "known"
    sql, args = cur.execute.call_args.args
    assert sql.lstrip().startswith("SELECT")
    assert "slack_source_reply_ts IS NULL" in sql
    assert args == ("org", "01INC", CHANNEL)


def test_update_webhook_for_an_incident_with_nothing_owed_queues_nothing():
    from routes.incidentio import tasks as incidentio

    cur = MagicMock()
    cur.rowcount = 0
    cur.fetchone.return_value = None  # its RCA is in Slack, or another channel is on record
    assert incidentio._record_slack_channel(cur, "org", UPDATE_FIELDS) is None


def test_incidentio_placeholder_is_dropped_from_the_webhook_fields():
    from routes.incidentio import tasks as incidentio

    payload = {"event_type": "public_incident.incident_created_v2",
               "public_incident.incident_created_v2": {"id": "01INC", "slack_channel_id": PLACEHOLDER}}
    fields = incidentio._extract_incident_fields(payload)
    assert fields["slack_channel_id"] == ""
    assert "slackChannelId" not in incidentio._build_alert_metadata(fields, payload["event_type"])


def test_invitation_looks_again_at_incidents_with_a_placeholder_on_record(incident, monkeypatch):
    incident.cur.fetchall.side_effect = [[], []]
    worker._bot_joined_channel("user", CHANNEL)
    sql, args = incident.cur.execute.call_args_list[0].args
    assert "slack_incident_channel !~ %s" in sql
    assert incident_channel.CHANNEL_ID_PATTERN in args


@pytest.mark.parametrize("fields", [
    {"incident_id": "01INC", "slack_channel_id": "", "is_alert": False},
    {"incident_id": "01ALERT", "slack_channel_id": CHANNEL, "is_alert": True},
])
def test_webhook_without_an_incident_channel_records_nothing(fields):
    from routes.incidentio import tasks as incidentio

    cur = MagicMock()
    assert incidentio._record_slack_channel(cur, "org", fields) is None
    cur.execute.assert_not_called()


@pytest.mark.parametrize("notices", [True, False])
def test_known_channel_queues_the_rca_and_only_a_new_one_the_notice(incident, monkeypatch, notices):
    finished, running = uuid4(), uuid4()
    incident.cur.fetchall.return_value = [("owner", finished, True), ("owner", running, False)]
    delivered, announced = [], []
    monkeypatch.setattr(worker, "queue_source_reply",
                        lambda owner, incident_id, again=False: delivered.append(incident_id))
    monkeypatch.setattr(worker, "queue_started_notice", lambda owner, incident_id: announced.append(incident_id))
    worker.queue_for_incident_channel("user", CHANNEL, notices=notices)
    assert delivered == [str(finished)]
    assert announced == ([str(running)] if notices else [])


def test_incident_update_event_records_the_channel_then_queues_after_commit(monkeypatch):
    from routes.incidentio import tasks as incidentio

    conn = MagicMock()
    conn.__enter__.return_value = conn
    cur = conn.cursor.return_value.__enter__.return_value
    cur.rowcount = 1
    order = []
    conn.commit.side_effect = lambda: order.append("commit")
    monkeypatch.setattr("utils.db.connection_pool.db_pool.get_admin_connection", lambda: conn)
    monkeypatch.setattr("utils.auth.stateless_auth.set_rls_context", lambda *args, **kwargs: "org")
    monkeypatch.setattr(incidentio, "_normalize_alert_severity", lambda *args, **kwargs: "high")
    monkeypatch.setattr(incidentio, "_upsert_alert", lambda *args, **kwargs: 7)
    monkeypatch.setattr(incidentio, "_incident_channel_learned",
                        lambda user, channel, notices: order.append(("queued", channel, notices)))
    fields = dict(UPDATE_FIELDS, severity="high")
    incidentio._store_and_process_event("user", "public_incident.incident_updated_v2", fields, {})
    assert order == ["commit", ("queued", CHANNEL, True)]

    order.clear()
    cur.rowcount, cur.fetchone.return_value = 0, (1,)  # the next update: channel already on record
    incidentio._store_and_process_event("user", "public_incident.incident_updated_v2", fields, {})
    assert order == ["commit", ("queued", CHANNEL, False)]
