"""The dispatcher's text path: every confirmed number is texted at once, one
slow send holds up nobody, there is no text for the start of an investigation,
and the "worth a look" text is its own channel."""

import threading
import time

import pytest

from utils.notifications import dispatcher, text_recipients, text_service

PHONES = ["+1415555%04d" % n for n in range(10)]


@pytest.fixture
def texting(monkeypatch):
    """Texting set up, ten confirmed numbers, both switches on, sends recorded."""
    state = {"sent": [], "prefs": {}, "phones": list(PHONES), "lock": threading.Lock()}

    def send_text(phone, body):
        with state["lock"]:
            state["sent"].append((phone, body))
        return True

    monkeypatch.setattr(text_service, "is_text_configured", lambda: True)
    monkeypatch.setattr(text_service, "send_text", send_text)
    monkeypatch.setattr(text_recipients, "org_recipients", lambda org_id: list(state["phones"]))
    monkeypatch.setattr(dispatcher, "get_org_preference", lambda org_id, key, default=None: state["prefs"].get(key, default))
    return state


def test_every_confirmed_number_gets_the_text(texting):
    assert dispatcher._send_texts("org-1", "hello") == len(PHONES)
    assert sorted(texting["sent"]) == sorted((phone, "hello") for phone in PHONES)


def test_numbers_are_texted_at_the_same_time(texting, monkeypatch):
    """Ten sends of 0.3 s each take about 0.3 s together, not 3 s in a row."""
    def slow_send(phone, body):
        time.sleep(0.3)
        return True

    monkeypatch.setattr(text_service, "send_text", slow_send)
    began = time.monotonic()
    assert dispatcher._send_texts("org-1", "hello") == len(PHONES)
    assert time.monotonic() - began < 1.5


def test_one_send_that_hangs_does_not_cost_the_others_their_text(texting, monkeypatch):
    """Before, three slow sends used up the whole allowance and everyone after
    them got nothing. Now the stuck one is left behind and the rest are sent."""
    monkeypatch.setattr(dispatcher, "_TEXT_BATCH_SECONDS", 0.5)
    stuck = threading.Event()
    delivered = []

    def send_text(phone, body):
        if phone == PHONES[0]:
            stuck.wait(5)
            return True
        delivered.append(phone)
        return True

    monkeypatch.setattr(text_service, "send_text", send_text)
    began = time.monotonic()
    try:
        assert dispatcher._send_texts("org-1", "hello") == len(PHONES) - 1
        assert time.monotonic() - began < 2
        assert sorted(delivered) == sorted(PHONES[1:])
    finally:
        stuck.set()


def test_a_send_linq_refuses_or_that_fails_is_not_counted(texting, monkeypatch):
    def send_text(phone, body):
        if phone == PHONES[0]:
            return False
        if phone == PHONES[1]:
            raise RuntimeError("boom")
        return True

    monkeypatch.setattr(text_service, "send_text", send_text)
    assert dispatcher._send_texts("org-1", "hello") == len(PHONES) - 2


def test_nothing_is_sent_when_texting_is_not_set_up_or_nobody_added_a_number(texting, monkeypatch):
    texting["phones"] = []
    assert dispatcher._send_texts("org-1", "hello") == 0
    texting["phones"] = list(PHONES)
    monkeypatch.setattr(text_service, "is_text_configured", lambda: False)
    assert dispatcher._send_texts("org-1", "hello") == 0
    assert texting["sent"] == []


def test_the_start_of_an_investigation_sends_no_text(texting, monkeypatch):
    monkeypatch.setattr(dispatcher, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda incident_id, user_id: {"incident_id": "i1", "alert_title": "High CPU"})
    monkeypatch.setattr(dispatcher, "_has_google_chat_connected", lambda user_id: False)
    monkeypatch.setattr(dispatcher, "_has_teams_connected", lambda user_id: False)
    monkeypatch.setattr(dispatcher, "_send_emails", lambda *args, **kwargs: None)
    dispatcher.notify_investigation_started("u1", "i1")
    assert texting["sent"] == []


def test_the_finished_investigation_text_follows_the_texts_switch(texting):
    incident = {"incident_id": "i1", "alert_title": "High CPU", "severity": "high", "aurora_summary": "Disk was full."}
    dispatcher._text_incident("org-1", "investigation_completed_text", incident)
    assert len(texting["sent"]) == len(PHONES)
    assert "Disk was full." in texting["sent"][0][1]

    texting["sent"].clear()
    texting["prefs"]["rca_text_notifications"] = False
    dispatcher._text_incident("org-1", "investigation_completed_text", incident)
    assert texting["sent"] == []


CANDIDATE = {"name": "checkout pods", "asset": "checkout", "hours_failing": 3.0}


def test_the_worth_a_look_text_says_how_many_numbers_it_reached(texting):
    assert dispatcher.notify_worth_a_look("org-1", CANDIDATE) == len(PHONES)
    assert all("worth a look" in body for _phone, body in texting["sent"])


@pytest.mark.parametrize("switch", ["rca_text_notifications", "rca_text_dynamic_alerting"])
def test_the_worth_a_look_text_follows_both_switches(texting, switch):
    texting["prefs"][switch] = False
    assert dispatcher.notify_worth_a_look("org-1", CANDIDATE) == 0
    assert dispatcher.worth_a_look_texts_wanted("org-1") is False
    assert texting["sent"] == []


def test_worth_a_look_texts_are_wanted_only_when_someone_would_get_one(texting, monkeypatch):
    assert dispatcher.worth_a_look_texts_wanted("org-1") is True
    texting["phones"] = []
    assert dispatcher.worth_a_look_texts_wanted("org-1") is False
    texting["phones"] = list(PHONES)
    monkeypatch.setattr(text_service, "is_text_configured", lambda: False)
    assert dispatcher.worth_a_look_texts_wanted("org-1") is False
