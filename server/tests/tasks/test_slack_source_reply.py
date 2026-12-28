import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID, uuid4, uuid5

import pytest
from requests import ReadTimeout, Response

from connectors.slack_connector.client import SlackAPIError
from tasks import slack_source_reply as worker
from utils.notifications import dispatcher


@pytest.fixture
def delivery(monkeypatch):
    incident = str(uuid4())
    data = {"incident_id": incident, "created_at": 1000, "alert_metadata": {},
            "aurora_status": "complete", "aurora_summary": "The sensor lost power.",
            "source_type": "sentry"}
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    monkeypatch.setattr(worker.db_pool, "get_admin_connection", lambda: conn)
    conn.__enter__.return_value = conn
    monkeypatch.setattr(worker, "set_rls_context", lambda *args: "org")
    monkeypatch.setattr(worker, "get_org_preference", lambda *args, **kwargs: True)
    monkeypatch.setattr(worker, "get_credentials_from_db", lambda *args: {"access_token": "test", "team_id": "T"})
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda *args: data)
    # Missing match defaults to a completed, error-free scan of the bot's channels.
    lookup = Mock(return_value=None)
    monkeypatch.setattr(worker, "_find_target", lookup)

    def run(attempts=0, errors=0, target=None, now=1001):
        monkeypatch.setattr(worker, "time", SimpleNamespace(time=lambda: now))
        cur.fetchone.side_effect = [(True,), (attempts, errors, target, True, None)]
        worker._deliver_source_reply("user", incident)
        target_json, _, failures, delay, reply, _, _, _ = cur.execute.call_args.args[1]
        run.target = json.loads(target_json) if target_json else None
        return reply, failures, delay

    run.incident = incident
    return run, lookup


def test_pending_retry_honors_connector_opt_out(delivery, monkeypatch):
    run, lookup = delivery
    monkeypatch.setattr(worker, "get_org_preference",
                        lambda org, key, **kwargs: key != "slack_sentry_rca_replies")
    assert run(attempts=1) == (None, 0, None)
    lookup.assert_not_called()


@pytest.mark.parametrize("now,attempts,errors,expected_delay", [
    (1001, 0, 0, 30), (1179, 1, 0, 1), (1180, 1, 0, None), (1600, 0, 0, None),
    (1001, 8, 0, 179), (1001, 9, 0, None), (1001, 9, 3, 30),
])
def test_missing_parent_final_scan_and_lookup_ceiling(delivery, now, attempts, errors, expected_delay):
    run, lookup = delivery
    assert run(attempts, errors, now=now) == (None, errors, expected_delay)
    lookup.assert_called_once()


@pytest.mark.parametrize("code", ["missing_scope", "invalid_auth", "token_revoked", "restricted_action_thread_locked"])
def test_permanent_rejection_stops_on_first_attempt(delivery, code):
    run, lookup = delivery
    lookup.side_effect = SlackAPIError(code)
    assert run() == (None, 1, None)


@pytest.mark.parametrize("errors,expected_delay", [(0, 240), (3, 240), (4, None)])
def test_slack_rate_limit_is_deferred_once_per_attempt(delivery, monkeypatch, errors, expected_delay):
    run, lookup = delivery
    lookup.side_effect = lambda cur, client, *args: client.list_bot_channels()
    response = Response()
    response.status_code = 429
    response.headers["Retry-After"] = "240"
    request = Mock(return_value=response)
    monkeypatch.setattr("connectors.slack_connector.client.requests.get", request)
    assert run(attempts=errors + 2, errors=errors) == (None, errors + 1, expected_delay)
    request.assert_called_once()


def test_incomplete_search_retries_after_window_closes_then_stops_on_fifth_failure(delivery):
    run, lookup = delivery
    lookup.side_effect = ValueError("Incomplete Slack history page")
    for errors, delay in enumerate([30, 60, 120, 240, None]):
        assert run(attempts=errors + 1, errors=errors, now=1300) == (None, errors + 1, delay)


def test_cleanup_rate_limit_retries_only_the_delete(delivery, monkeypatch):
    run, lookup = delivery
    lookup.return_value = {"channel": "C", "ts": "1000", "team": "T"}
    post = Mock(return_value={"ts": "1001", "message": {}})
    monkeypatch.setattr("utils.notifications.slack_notification_service.send_source_rca_reply", post)
    response = Response()
    response.status_code = 429
    response.headers["Retry-After"] = "180"
    request = Mock(return_value=response)
    monkeypatch.setattr("connectors.slack_connector.client.requests.post", request)
    assert run() == (None, 1, 180)
    assert lookup.return_value["unthreaded_ts"] == "1001"
    assert run(attempts=1, errors=1, target=lookup.return_value) == (None, 2, 180)
    assert request.call_count == 2
    post.assert_called_once()
    lookup.assert_called_once()


# --- a retry after an attempt that reached the post ---------------------------------------

PARENT = "1000.000100"
THREAD = {"channel": "C", "ts": PARENT, "team": "T"}


def _answer(payload, status=200, headers=None):
    response = Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    response.headers.update(headers or {})
    return response


@pytest.fixture
def slack(delivery, monkeypatch):
    """Slack's side of one alert thread, behind the real client and the real reply
    functions: what chat.postMessage kept and what conversations.replies answers."""
    _, lookup = delivery
    lookup.side_effect = lambda cur, client, org, team, data, target: target or dict(THREAD)
    state = SimpleNamespace(replies=[], posts=[], reads=[], deleted=[], lose_response=False,
                            read_answer=None, place_in_thread=True)

    def post(url, headers=None, json=None, timeout=None):
        if url.endswith("/chat.delete"):
            state.deleted.append(json["ts"])
            return _answer({"ok": True})
        assert url.endswith("/chat.postMessage")
        state.posts.append(json)
        message = {"ts": f"2000.00000{len(state.posts)}", "metadata": json.get("metadata")}
        if state.place_in_thread:
            message["thread_ts"] = json["thread_ts"]
            state.replies.append(message)
        if state.lose_response:
            state.lose_response = False
            raise ReadTimeout("Slack kept the post; its response never arrived")
        return _answer({"ok": True, "ts": message["ts"], "message": message})

    def get(url, headers=None, params=None, timeout=None):
        assert url.endswith("/conversations.replies")
        state.reads.append(dict(params))
        if state.read_answer is not None:  # a Response is falsy when its status is an error
            return state.read_answer
        return _answer({"ok": True, "messages": [{"ts": PARENT}, *state.replies]})

    monkeypatch.setattr("connectors.slack_connector.client.requests.post", post)
    monkeypatch.setattr("connectors.slack_connector.client.requests.get", get)
    return state


def _retried(**extra):
    """The stored target of a delivery whose earlier attempt reached the post."""
    return dict(THREAD, post_attempted_at=1001, **extra)


def test_first_attempt_posts_once_with_its_delivery_id_and_reads_nothing(delivery, slack):
    run, _ = delivery
    assert run() == ("2000.000001", 0, None)
    assert slack.reads == []
    [post] = slack.posts
    delivery_id = str(uuid5(UUID(run.incident), "slack-source-reply"))
    assert post["client_msg_id"] == delivery_id
    assert post["metadata"] == {"event_type": "aurora_rca_reply", "event_payload": {"delivery_id": delivery_id}}
    assert run.target == _retried()


def test_retry_after_a_lost_response_keeps_the_reply_slack_already_has(delivery, slack):
    run, _ = delivery
    slack.lose_response = True
    assert run(now=1001.6080112) == (None, 1, 30)
    assert run.target == dict(THREAD, post_attempted_at=1001.6080112)
    assert run(attempts=1, errors=1, target=run.target, now=1040) == ("2000.000001", 1, None)
    assert len(slack.posts) == 1
    assert slack.reads == [{"channel": "C", "ts": PARENT, "limit": 200, "include_all_metadata": "true",
                            "oldest": "941.608011"}]


def test_retry_posts_when_slack_never_got_the_first_attempt(delivery, slack):
    run, _ = delivery
    assert run(attempts=1, errors=1, target=_retried()) == ("2000.000001", 1, None)
    assert len(slack.reads) == 1 and len(slack.posts) == 1


def test_other_aurora_replies_in_the_thread_do_not_stand_in_for_this_delivery(delivery, slack):
    # A failed run's message, an RCA reply without an id, another incident's RCA and a
    # reply read without its payload are all different posts.
    run, _ = delivery
    slack.replies += [
        {"ts": "1500.000001", "text": "Investigation failed"},
        {"ts": "1500.000002", "text": "Root cause analysis", "metadata": None},
        {"ts": "1500.000003", "metadata": {"event_type": "aurora_rca_reply",
                                           "event_payload": {"delivery_id": str(uuid4())}}},
        {"ts": "1500.000004", "metadata": {"event_type": "aurora_rca_reply"}},
        {"ts": "1500.000005", "metadata": {"event_type": "task_created", "event_payload": {
            "delivery_id": str(uuid5(UUID(run.incident), "slack-source-reply"))}}},
    ]
    assert run(attempts=1, errors=1, target=_retried()) == ("2000.000001", 1, None)
    assert len(slack.posts) == 1


def test_rate_limited_thread_read_posts_nothing_and_waits_as_long_as_slack_asked(delivery, slack):
    run, _ = delivery
    slack.read_answer = _answer({}, status=429, headers={"Retry-After": "75"})
    assert run(attempts=1, errors=1, target=_retried()) == (None, 2, 75)
    assert slack.posts == []
    assert run.target == _retried()


def test_thread_that_could_not_be_read_to_its_end_posts_nothing(delivery, slack):
    run, _ = delivery
    slack.read_answer = _answer({"ok": True, "messages": [{"ts": PARENT}], "has_more": True})
    assert run(attempts=1, errors=1, target=_retried()) == (None, 2, 60)
    assert slack.posts == []


def test_failed_thread_read_posts_nothing(delivery, slack):
    run, _ = delivery
    slack.read_answer = _answer({"ok": False, "error": "internal_error"})
    assert run(attempts=1, errors=1, target=_retried()) == (None, 2, 60)
    assert slack.posts == []


def test_parent_gone_on_retry_posts_and_removes_the_stray_as_before(delivery, slack):
    run, _ = delivery
    slack.read_answer = _answer({"ok": False, "error": "thread_not_found"})
    slack.place_in_thread = False
    assert run(attempts=1, errors=1, target=_retried()) == (None, 1, None)
    assert slack.deleted == ["2000.000001"]
    assert run.target == _retried()


def test_alert_matched_again_in_another_thread_is_posted_without_a_read(delivery, slack):
    run, lookup = delivery
    lookup.side_effect = lambda *args: {"channel": "C2", "ts": "1000.000200", "team": "T"}
    assert run(attempts=1, errors=1, target=dict(THREAD, post_attempted_at=900)) == ("2000.000001", 1, None)
    assert slack.reads == []
    assert run.target == {"channel": "C2", "ts": "1000.000200", "team": "T", "post_attempted_at": 1001}


def test_lookup_retries_before_any_post_never_read_the_thread(delivery, slack):
    run, lookup = delivery
    lookup.side_effect = None
    assert run() == (None, 0, 30)
    assert run.target is None
    lookup.side_effect = lambda cur, client, org, team, data, target: target or dict(THREAD)
    assert run(attempts=1) == ("2000.000001", 0, None)
    assert slack.reads == []
