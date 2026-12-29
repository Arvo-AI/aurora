"""Slack behind the real client, and one incident.io incident with its own channel:
what the tests of the RCA post and of its updates share."""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from requests import ReadTimeout, Response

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
        member=True, posts=[], pins=[], lose_response=False, pin_error=None, unpin_error=None, info_answer=None,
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
        if url.endswith("/pins.remove"):
            if state.unpin_error:
                return _answer({"ok": False, "error": state.unpin_error})
            if (json["channel"], json["timestamp"]) not in state.pins:
                return _answer({"ok": False, "error": "no_pin"})
            state.pins.remove((json["channel"], json["timestamp"]))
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
    # Imported here: conftest.py loads this module for every test in the directory.
    from tasks import slack_source_reply as worker
    from utils.notifications import dispatcher, incident_channel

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
