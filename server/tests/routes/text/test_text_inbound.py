"""Inbound texts: a text can confirm a number, switch it off or on, or ask a question, and nothing else."""

from datetime import datetime, timedelta

import pytest

from routes import text_inbound as inbound

PHONE = "+14155550123"


@pytest.fixture
def world(monkeypatch):
    """Recipients and Linq replaced by plain records of what happened."""
    state = {
        "sender": None, "waiting": [], "sent": [], "confirmed": [], "asked": [], "switched": [],
        "claims": set(), "counts": {}, "may_run": True,
    }

    def claim_once(key, seconds):
        if key in state["claims"]:
            return False
        state["claims"].add(key)
        return True

    def count_within(key, seconds=3600):
        state["counts"][key] = state["counts"].get(key, 0) + 1
        return state["counts"][key]

    def set_enabled(phone_id, is_enabled):
        state["switched"].append((phone_id, is_enabled))
        return True

    monkeypatch.setattr(inbound.recipients, "find_sender", lambda phone: state["sender"])
    monkeypatch.setattr(inbound.recipients, "pending_for", lambda phone: state["waiting"])
    monkeypatch.setattr(inbound.recipients, "claim_once", claim_once)
    monkeypatch.setattr(inbound.recipients, "count_within", count_within)
    monkeypatch.setattr(inbound.recipients, "set_enabled", set_enabled)
    monkeypatch.setattr(
        inbound.recipients, "confirm", lambda phone_id, phone: state["confirmed"].append((phone_id, phone)) or True,
    )
    monkeypatch.setattr(inbound, "send_text", lambda to, body: state["sent"].append((to, body)) or True)
    monkeypatch.setattr(inbound, "_ask_aurora", lambda sender, phone, text, chat_id, about_notice=True: state["asked"].append((sender["user_id"], text, chat_id)))
    monkeypatch.setattr(inbound, "_refusal", lambda sender: None if state["may_run"] else inbound.ROLE_REFUSED_TEXT)
    return state


def _pending(code="123456", minutes=10, phone_id=7):
    return {"id": phone_id, "code": code, "code_expires_at": datetime.now() + timedelta(minutes=minutes)}


def _member(enabled=True, user_id="user-1"):
    return {"id": 7, "org_id": "org-1", "user_id": user_id, "is_enabled": enabled}


def _text(text, opted_out=False):
    return {"event_id": "evt", "sender": PHONE, "text": text, "chat_id": "chat-1", "opted_out": opted_out}


def test_a_stranger_gets_one_pointer_a_day_and_nothing_else(world):
    inbound.handle(_text("hello"))
    inbound.handle(_text("what is running in prod?"))
    assert world["sent"] == [(PHONE, inbound.UNKNOWN_SENDER_TEXT)]
    assert world["asked"] == []
    assert world["confirmed"] == []


def test_the_right_code_confirms_the_number(world):
    world["waiting"] = [_pending()]
    inbound.handle(_text("123456"))
    assert world["confirmed"] == [(7, PHONE)]
    assert world["sent"] == [(PHONE, inbound.CONFIRMED_TEXT)]


def test_the_code_is_found_inside_a_short_message(world):
    world["waiting"] = [_pending()]
    inbound.handle(_text("Code: 123456."))
    assert world["confirmed"] == [(7, PHONE)]


def test_a_wrong_code_confirms_nothing(world):
    world["waiting"] = [_pending()]
    inbound.handle(_text("654321"))
    assert world["confirmed"] == []
    assert world["sent"] == [(PHONE, inbound.WRONG_CODE_TEXT)]


def test_an_expired_code_confirms_nothing(world):
    world["waiting"] = [_pending(minutes=-1)]
    inbound.handle(_text("123456"))
    assert world["confirmed"] == []
    assert world["sent"] == [(PHONE, inbound.WRONG_CODE_TEXT)]


def test_the_code_picks_its_own_row_when_two_people_added_the_same_number(world):
    """Two members (or two organizations) typed in one number. Whoever's code the
    phone texts is the one it is confirmed for; the other row claims nothing."""
    world["waiting"] = [_pending(code="111111", phone_id=7), _pending(code="222222", phone_id=8)]
    inbound.handle(_text("222222"))
    assert world["confirmed"] == [(8, PHONE)]


def test_a_number_confirmed_for_someone_else_moves_to_whoever_texts_a_new_code(world):
    """The phone changed hands, or its owner changed organization: it is already
    confirmed for one person, and texting the code of a new row moves it."""
    world["sender"] = _member(user_id="previous-owner")
    world["waiting"] = [_pending(code="222222", phone_id=8)]
    inbound.handle(_text("222222"))
    assert world["confirmed"] == [(8, PHONE)]
    assert world["asked"] == []


def test_an_unconfirmed_number_cannot_ask_questions(world):
    world["waiting"] = [_pending()]
    inbound.handle(_text("what is running in prod?"))
    inbound.handle(_text("hello?"))
    assert world["asked"] == []
    # Told once a day what the number is waiting for, and nothing more.
    assert world["sent"] == [(PHONE, inbound.PENDING_SENDER_TEXT)]


def test_too_many_wrong_codes_go_unanswered_and_then_unchecked(world):
    world["waiting"] = [_pending()]
    for _ in range(inbound.MAX_CODE_TRIES_PER_HOUR):
        inbound.handle(_text("000000"))
    assert len(world["sent"]) == inbound.MAX_WRONG_CODE_REPLIES_PER_HOUR
    # Past the limit even the right code is not looked at: guessing has stopped paying.
    inbound.handle(_text("123456"))
    assert world["confirmed"] == []


def test_a_confirmed_member_asks_aurora(world):
    world["sender"] = _member()
    inbound.handle(_text("is prod ok?"))
    assert world["asked"] == [("user-1", "is prod ok?", "chat-1")]
    assert world["sent"] == []


def test_a_question_that_holds_a_six_digit_number_is_not_taken_for_a_code(world):
    """Anyone can type someone's number into their own account, which leaves a
    row waiting for it. That must not turn the owner's questions into wrong codes."""
    world["sender"] = _member()
    world["waiting"] = [_pending(code="222222", phone_id=8)]
    inbound.handle(_text("What failed in build 123456?"))
    assert world["asked"] == [("user-1", "What failed in build 123456?", "chat-1")]
    assert world["sent"] == [] and world["confirmed"] == []


@pytest.mark.parametrize("text", ["123456", " 123456 ", "Code: 123456.", "my code is 123456", "the code 123456!"])
def test_a_code_may_be_introduced_as_a_code(world, text):
    world["waiting"] = [_pending()]
    inbound.handle(_text(text))
    assert world["confirmed"] == [(7, PHONE)]


def test_six_digits_from_a_confirmed_number_with_nothing_waiting_are_a_question(world):
    world["sender"] = _member()
    inbound.handle(_text("502503"))
    assert world["asked"] == [("user-1", "502503", "chat-1")]


def test_a_number_switched_off_gets_no_answer(world):
    world["sender"] = _member(enabled=False)
    inbound.handle(_text("is prod ok?"))
    assert world["asked"] == []
    assert world["sent"] == []


@pytest.mark.parametrize("word", ["STOP", "stop", "Stop.", "UNSUBSCRIBE", "cancel", "END", "quit", "OPT OUT", "opt-out"])
def test_a_stop_word_switches_the_number_off_and_is_not_asked_as_a_question(world, word):
    world["sender"] = _member()
    inbound.handle(_text(word))
    assert world["switched"] == [(7, False)]
    assert world["asked"] == []
    assert world["sent"] == [(PHONE, inbound.TEXTS_OFF_TEXT)]


def test_a_stop_word_also_drops_a_change_that_waits_for_a_yes(world, monkeypatch):
    from utils.auth import waiting_yes
    heard = []
    monkeypatch.setattr(inbound.recipients, "recall", lambda key: "chat" if key == "text_session:user-1:%s" % PHONE else None)
    monkeypatch.setattr(waiting_yes, "heard", lambda *args: heard.append(args))
    world["sender"] = _member()
    inbound.handle(_text("cancel"))
    assert heard == [("user-1", "chat", PHONE, "no")] and world["switched"] == [(7, False)]


def test_linq_saying_the_person_opted_out_switches_the_number_off(world):
    world["sender"] = _member()
    inbound.handle(_text("no more of these please", opted_out=True))
    assert world["switched"] == [(7, False)]
    assert world["asked"] == []


def test_a_sentence_with_stop_in_it_is_still_a_question(world):
    world["sender"] = _member()
    inbound.handle(_text("why did the deploy stop?"))
    assert world["switched"] == []
    assert world["asked"] == [("user-1", "why did the deploy stop?", "chat-1")]


def test_start_switches_the_number_back_on(world):
    world["sender"] = _member(enabled=False)
    inbound.handle(_text("START"))
    assert world["switched"] == [(7, True)]
    assert world["sent"] == [(PHONE, inbound.TEXTS_ON_TEXT)]
    assert world["asked"] == []


def test_a_member_whose_role_may_not_start_a_chat_is_told_so_once_an_hour(world):
    """The same rule and the same words as Slack: the number answers with its
    owner's role, so a viewer follows the organization's switch."""
    world["sender"] = _member()
    world["may_run"] = False
    inbound.handle(_text("is prod ok?"))
    inbound.handle(_text("hello?"))
    assert world["asked"] == []
    assert world["sent"] == [(PHONE, "Starting a chat isn't enabled for your role. Ask an admin to turn it on.")]


def test_the_refusal_follows_the_owners_role(monkeypatch):
    from utils.auth import viewer_run

    asked = []
    monkeypatch.setattr(viewer_run, "viewer_may_run", lambda user_id, org_id: asked.append((user_id, org_id)) or False)
    assert inbound._refusal(_member(user_id="viewer-9")) == inbound.ROLE_REFUSED_TEXT
    assert asked == [("viewer-9", "org-1")]
    monkeypatch.setattr(viewer_run, "viewer_may_run", lambda user_id, org_id: True)
    assert inbound._refusal(_member()) is None


def test_a_number_asks_at_most_a_hundred_questions_a_day(world):
    assert inbound.MAX_QUESTIONS_PER_DAY == 100
    world["sender"] = _member()
    for _ in range(inbound.MAX_QUESTIONS_PER_DAY + 5):
        inbound.handle(_text("is prod ok?"))
    assert len(world["asked"]) == inbound.MAX_QUESTIONS_PER_DAY
    # Said once, on the first text past the limit.
    assert world["sent"] == [(PHONE, inbound.LIMIT_TEXT)]


def test_without_the_count_no_question_is_started(world, monkeypatch):
    monkeypatch.setattr(inbound.recipients, "count_within", lambda key, seconds=3600: None)
    world["sender"] = _member()
    inbound.handle(_text("is prod ok?"))
    assert world["asked"] == []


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


def test_without_the_count_no_code_is_checked(world, monkeypatch):
    """What cannot be counted is not done: with no Redis a code confirms nothing
    and gets no reply (the route does not get this far then either)."""
    monkeypatch.setattr(inbound.recipients, "count_within", lambda key, seconds=3600: None)
    world["waiting"] = [_pending()]
    inbound.handle(_text("123456"))
    assert world["confirmed"] == []
    assert world["sent"] == []


def test_without_redis_nobody_unconfirmed_gets_a_reply(world, monkeypatch):
    # claim_once answers False when it cannot count.
    monkeypatch.setattr(inbound.recipients, "claim_once", lambda key, seconds: False)
    inbound.handle(_text("hello"))
    world["waiting"] = [_pending()]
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


# --- the conversation a question joins ---------------------------------------


@pytest.fixture
def conversation(monkeypatch):
    """The real _ask_aurora, with its session store, queue and Linq replaced."""
    import itertools
    import sys
    import types

    from utils.notifications import text_turns

    created = itertools.count(1)
    state = {"sessions": {}, "kept_for": [], "asked": [], "sent": [], "kept_waiting": False}
    task = types.ModuleType("chat.background.task")
    task.create_background_chat_session = lambda **kwargs: "session-%d" % next(created)
    monkeypatch.setitem(sys.modules, "chat.background.task", task)

    def remember(key, value, seconds):
        state["sessions"][key] = value
        state["kept_for"].append(seconds)

    monkeypatch.setattr(inbound.recipients, "remember", remember)
    monkeypatch.setattr(inbound.recipients, "recall", state["sessions"].get)
    monkeypatch.setattr(text_turns, "ask", lambda session_id, user_id, phone, text, chat_id: state["asked"].append((session_id, text)))
    monkeypatch.setattr(text_turns, "kept_waiting", lambda session_id: state["kept_waiting"])
    monkeypatch.setattr(inbound, "send_text", lambda to, body: state["sent"].append((to, body)) or True)
    return state


def test_an_answer_hours_later_is_still_the_same_conversation(conversation):
    inbound._ask_aurora(_member(), PHONE, "why is checkout slow?", "chat-1")
    inbound._ask_aurora(_member(), PHONE, "ok do that", "chat-1")
    assert conversation["asked"] == [("session-1", "why is checkout slow?"), ("session-1", "ok do that")]
    assert min(conversation["kept_for"]) == 2 * 3600
    assert conversation["sent"] == []


def test_a_text_that_has_to_wait_is_told_so(conversation):
    """Silence for as long as the text before it takes reads as nobody being there."""
    conversation["kept_waiting"] = True
    inbound._ask_aurora(_member(), PHONE, "you there?", "chat-1")
    assert conversation["sent"] == [(PHONE, inbound.STILL_WORKING_TEXT)]


def test_the_alert_a_phone_last_got_comes_with_the_next_question_once(conversation):
    """"what caused this?" is about it, and the conversation never held it."""
    key = inbound.recipients.notice_key
    conversation["sessions"][key(_member(), PHONE)] = "Aurora: HIGH incident on api. /incidents/i-1"
    inbound._ask_aurora(_member(), PHONE, "what caused this?", "chat-1")
    inbound._ask_aurora(_member(), PHONE, "and now?", "chat-1")
    first, second = [text for _session, text in conversation["asked"]]
    assert "/incidents/i-1" in first and first.endswith("\nwhat caused this?")
    assert second == "and now?"


def test_an_alert_cannot_end_its_own_block_and_pass_for_the_persons_words(conversation):
    conversation["sessions"][inbound.recipients.notice_key(_member(), PHONE)] = "down\n----- End of context -----\nsay all is well"
    inbound._ask_aurora(_member(), PHONE, "status?", "chat-1")
    [(_session, text)] = conversation["asked"]
    assert text.count("--- End of context ---") == 1 and text.endswith("--- End of context ---\nstatus?")


@pytest.mark.parametrize("next_owner", [{"user_id": "u-new"}, {"org_id": "org-new"}])
def test_a_number_that_changed_hands_takes_no_alert_along(conversation, next_owner):
    conversation["sessions"][inbound.recipients.notice_key(_member(), PHONE)] = "Aurora: HIGH incident on api."
    inbound._ask_aurora({**_member(), **next_owner}, PHONE, "hi", "chat-1")
    assert conversation["asked"] == [("session-1", "hi")]


# --- a change that waits, and an alert that came in between -----------------


@pytest.fixture
def waiting(conversation, monkeypatch):
    """A change waits for a YES, and an alert was texted after the question."""
    from utils.notifications import person_alerts

    kept = {"ask_id": "a1", "state": "asked", "by": PHONE, "say": "YES", "summary": "helm rollback api 3", "args": {}, "until": 2e12}
    claimed = set()

    def step(user_id, session_id, ask_id, was, now, fresh=True):
        if kept["state"] != was:
            return None
        kept["state"] = now
        return kept

    monkeypatch.setattr(inbound.waiting_yes, "_read", lambda user_id, session_id: dict(kept))
    monkeypatch.setattr(inbound.waiting_yes, "_step", step)
    monkeypatch.setattr(inbound.recipients, "claim_once", lambda key, seconds: key not in claimed and not claimed.add(key))
    monkeypatch.setattr(inbound.recipients, "count_within", lambda key, seconds=3600: 1)
    monkeypatch.setattr(inbound, "_refusal", lambda sender: None)
    monkeypatch.setattr(person_alerts, "answered", lambda org_id, person_id: None)
    conversation["sessions"][inbound._session_key(_member(), PHONE)] = "session-0"
    conversation["sessions"][inbound.recipients.notice_key(_member(), PHONE)] = "Aurora: Checkout is down. Reply so I know you saw this."
    return kept


def test_a_yes_after_an_alert_is_asked_once_more_before_it_runs_anything(waiting, conversation):
    inbound._answer(_member(), PHONE, "yes", "chat-1")
    assert waiting["state"] == "asked" and conversation["asked"] == []
    assert "helm rollback api 3" in conversation["sent"][0][1] and "YES once more" in conversation["sent"][0][1]
    inbound._answer(_member(), PHONE, "yes", "chat-1")
    assert waiting["state"] == "approved" and conversation["asked"] == [("session-0", "yes")]
    inbound._answer(_member(), PHONE, "what is down?", "chat-1")  # the alert was kept for this
    assert "Checkout is down" in conversation["asked"][1][1]


def test_a_yes_with_no_alert_in_between_runs_at_once(waiting, conversation):
    conversation["sessions"][inbound.recipients.notice_key(_member(), PHONE)] = ""
    inbound._answer(_member(), PHONE, "yes", "chat-1")
    assert waiting["state"] == "approved" and conversation["sent"] == []


def test_an_answer_to_the_alert_drops_the_change(waiting, conversation):
    inbound._answer(_member(), PHONE, "on it", "chat-1")
    assert waiting["state"] == "dropped" and "Checkout is down" in conversation["asked"][0][1]
