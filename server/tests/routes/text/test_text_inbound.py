"""Inbound texts: a text can confirm a number or ask a question, and nothing else."""

from datetime import datetime, timedelta

import pytest

from routes import text_inbound as inbound

PHONE = "+14155550123"


@pytest.fixture
def world(monkeypatch):
    """Recipients and Linq replaced by plain records of what happened."""
    state = {"sender": None, "sent": [], "confirmed": [], "asked": [], "claims": set(), "counts": {}}

    def claim_once(key, seconds):
        if key in state["claims"]:
            return False
        state["claims"].add(key)
        return True

    def count_within(key, seconds=3600):
        state["counts"][key] = state["counts"].get(key, 0) + 1
        return state["counts"][key]

    monkeypatch.setattr(inbound.recipients, "find_sender", lambda phone: state["sender"])
    monkeypatch.setattr(inbound.recipients, "claim_once", claim_once)
    monkeypatch.setattr(inbound.recipients, "count_within", count_within)
    monkeypatch.setattr(inbound.recipients, "confirm", lambda phone_id: state["confirmed"].append(phone_id) or True)
    monkeypatch.setattr(inbound, "send_text", lambda to, body: state["sent"].append((to, body)) or True)
    monkeypatch.setattr(inbound, "_ask_aurora", lambda sender, phone, text, chat_id: state["asked"].append((sender["user_id"], text, chat_id)))
    return state


def _pending(code="123456", minutes=10):
    return {"id": 7, "org_id": "org-1", "user_id": "user-1", "is_verified": False, "is_enabled": True,
            "code": code, "code_expires_at": datetime.now() + timedelta(minutes=minutes)}


def _member(enabled=True):
    return {"id": 7, "org_id": "org-1", "user_id": "user-1", "is_verified": True, "is_enabled": enabled,
            "code": None, "code_expires_at": None}


def _text(text):
    return {"event_id": "evt", "sender": PHONE, "text": text, "chat_id": "chat-1"}


def test_a_stranger_gets_one_pointer_a_day_and_nothing_else(world):
    inbound.handle(_text("hello"))
    inbound.handle(_text("what is running in prod?"))
    assert world["sent"] == [(PHONE, inbound.UNKNOWN_SENDER_TEXT)]
    assert world["asked"] == []
    assert world["confirmed"] == []


def test_the_right_code_confirms_the_number(world):
    world["sender"] = _pending()
    inbound.handle(_text("123456"))
    assert world["confirmed"] == [7]
    assert world["sent"] == [(PHONE, inbound.CONFIRMED_TEXT)]


def test_the_code_is_found_inside_a_short_message(world):
    world["sender"] = _pending()
    inbound.handle(_text("Code: 123456."))
    assert world["confirmed"] == [7]


def test_a_wrong_code_confirms_nothing(world):
    world["sender"] = _pending()
    inbound.handle(_text("654321"))
    assert world["confirmed"] == []
    assert world["sent"] == [(PHONE, inbound.WRONG_CODE_TEXT)]


def test_an_expired_code_confirms_nothing(world):
    world["sender"] = _pending(minutes=-1)
    inbound.handle(_text("123456"))
    assert world["confirmed"] == []
    assert world["sent"] == [(PHONE, inbound.WRONG_CODE_TEXT)]


def test_an_unconfirmed_number_cannot_ask_questions(world):
    world["sender"] = _pending()
    inbound.handle(_text("what is running in prod?"))
    inbound.handle(_text("hello?"))
    assert world["asked"] == []
    # Told once a day what the number is waiting for, and nothing more.
    assert world["sent"] == [(PHONE, inbound.PENDING_SENDER_TEXT)]


def test_too_many_wrong_codes_go_unanswered(world):
    world["sender"] = _pending()
    for _ in range(inbound.MAX_WRONG_CODE_REPLIES_PER_HOUR + 3):
        inbound.handle(_text("000000"))
    assert len(world["sent"]) == inbound.MAX_WRONG_CODE_REPLIES_PER_HOUR
    assert world["confirmed"] == []


def test_a_confirmed_member_asks_aurora(world):
    world["sender"] = _member()
    inbound.handle(_text("is prod ok?"))
    assert world["asked"] == [("user-1", "is prod ok?", "chat-1")]
    assert world["sent"] == []


def test_a_number_switched_off_gets_no_answer(world):
    world["sender"] = _member(enabled=False)
    inbound.handle(_text("is prod ok?"))
    assert world["asked"] == []
    assert world["sent"] == []


def test_inbound_route_is_open_at_the_internal_secret_gate():
    """Linq cannot send X-Internal-Secret: the gate has to let the route through
    so the signature check, not a 403, decides."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[3] / "main_compute.py").read_text()
    prefixes = next(
        node.value for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_OPEN_PREFIXES" for target in node.targets)
    )
    open_paths = {item.value for item in prefixes.elts if isinstance(item, ast.Constant)}
    assert "/text/inbound" in open_paths


def test_without_redis_the_right_code_still_confirms_and_a_wrong_one_gets_no_reply(world, monkeypatch):
    monkeypatch.setattr(inbound.recipients, "count_within", lambda key, seconds=3600: None)
    world["sender"] = _pending()
    inbound.handle(_text("000000"))
    assert world["sent"] == []
    inbound.handle(_text("123456"))
    assert world["confirmed"] == [7]
    assert world["sent"] == [(PHONE, inbound.CONFIRMED_TEXT)]


def test_without_redis_nobody_unconfirmed_gets_a_reply(world, monkeypatch):
    # claim_once answers False when it cannot count.
    monkeypatch.setattr(inbound.recipients, "claim_once", lambda key, seconds: False)
    inbound.handle(_text("hello"))
    world["sender"] = _pending()
    inbound.handle(_text("hello"))
    assert world["sent"] == []


def test_a_delivery_is_handled_once_whatever_the_event_says(world, monkeypatch):
    """Dedupe is on the signed webhook-id, so an event without an id of its own
    cannot make every later text look like a repeat."""
    from flask import Flask

    app = Flask(__name__)
    app.register_blueprint(inbound.text_inbound_bp)
    handled = []
    monkeypatch.setattr(inbound, "verify_webhook", lambda headers, raw: True)
    monkeypatch.setattr(inbound, "handle", lambda message: handled.append(message["text"]))
    event = {"event_type": "message.received", "data": {
        "direction": "inbound", "sender_handle": {"handle": PHONE},
        "parts": [{"type": "text", "value": "is prod ok?"}],
    }}
    client = app.test_client()
    for delivery in ("msg_1", "msg_1", "msg_2"):
        response = client.post("/text/inbound", json=event, headers={"webhook-id": delivery})
        assert response.status_code == 200
    assert handled == ["is prod ok?", "is prod ok?"]
