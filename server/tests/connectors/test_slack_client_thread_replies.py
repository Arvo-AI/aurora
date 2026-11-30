"""SlackClient.get_thread_replies_since reads the replies after a time with their message
metadata, and send_message can attach that metadata."""

from unittest.mock import patch

import pytest

from connectors.slack_connector.client import SlackAPIError, SlackClient

PARENT = "1700000000.000001"
TAG = {"event_type": "aurora_rca_reply", "event_payload": {"delivery_id": "d-1"}}


def _client_answering(answer):
    client, asked = SlackClient("xoxb-test"), []

    def fake_request(method, endpoint, data=None, timeout=30, max_retries=3):
        assert (method, endpoint) == ("GET", "conversations.replies")
        asked.append(dict(data))
        if isinstance(answer, Exception):
            raise answer
        return answer

    return client, fake_request, asked


def test_replies_come_back_with_their_metadata():
    client, req, asked = _client_answering({"ok": True, "has_more": False, "messages": [
        {"ts": PARENT}, {"ts": "1700000002.000001", "metadata": TAG}]})
    with patch.object(client, "_make_request", side_effect=req):
        messages = client.get_thread_replies_since("C1", PARENT, 1699999940.5)
    assert [m["ts"] for m in messages] == [PARENT, "1700000002.000001"]
    assert messages[-1]["metadata"] == TAG
    assert asked == [{"channel": "C1", "ts": PARENT, "limit": 200, "include_all_metadata": "true",
                      "oldest": "1699999940.500000"}]


def test_oldest_is_sent_with_six_decimals():
    # Live Slack leaves the replies out when `oldest` has seven, which is how Python
    # prints most float timestamps: str(1796058541.6080112) == "1796058541.6080112".
    client, req, asked = _client_answering({"ok": True, "messages": [{"ts": PARENT}]})
    with patch.object(client, "_make_request", side_effect=req):
        client.get_thread_replies_since("C1", PARENT, 1796058541.6080112)
    assert asked[0]["oldest"] == "1796058541.608011"


def test_more_replies_than_one_request_returns_is_an_error_not_a_short_answer():
    # Live Slack's cursor skips a reply at each page boundary when `oldest` is set,
    # so a second page is never followed.
    client, req, asked = _client_answering({"ok": True, "messages": [{"ts": PARENT}], "has_more": True,
                                            "response_metadata": {"next_cursor": "page-2"}})
    with patch.object(client, "_make_request", side_effect=req):
        with pytest.raises(ValueError, match="Incomplete Slack thread page"):
            client.get_thread_replies_since("C1", PARENT, 1699999940.5)
    assert len(asked) == 1


def test_a_missing_thread_is_reported_as_slack_reports_it():
    client, req, _ = _client_answering(SlackAPIError("thread_not_found"))
    with patch.object(client, "_make_request", side_effect=req):
        with pytest.raises(SlackAPIError) as refused:
            client.get_thread_replies_since("C1", PARENT, 1699999940.5)
    assert refused.value.error == "thread_not_found"


def test_send_message_attaches_metadata_only_when_given():
    client, sent = SlackClient("xoxb-test"), []

    def fake_request(method, endpoint, data=None, **kwargs):
        sent.append((method, endpoint, dict(data)))
        return {"ok": True, "ts": "1700000003.000001"}

    with patch.object(client, "_make_request", side_effect=fake_request):
        client.send_message("C1", "report", thread_ts=PARENT, client_msg_id="d-1", metadata=TAG)
        client.send_message("C1", "plain")
    assert sent[0] == ("POST", "chat.postMessage", {"channel": "C1", "text": "report", "thread_ts": PARENT,
                                                     "client_msg_id": "d-1", "metadata": TAG})
    assert sent[1] == ("POST", "chat.postMessage", {"channel": "C1", "text": "plain"})
