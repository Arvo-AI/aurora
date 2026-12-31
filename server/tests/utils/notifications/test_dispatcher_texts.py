"""The dispatcher's text path: every confirmed number is texted at once, one
slow send holds up nobody, there is no text for the start of an investigation,
and the "worth a look" text is its own channel."""

import threading
import time

import pytest

from utils.notifications import dispatcher, text_recipients, text_service

PHONES = ["+1415555%04d" % n for n in range(10)]
CANDIDATE = {"name": "checkout pods", "asset": "checkout", "hours_failing": 3.0}


@pytest.fixture
def texting(monkeypatch):
    """Texting set up, ten confirmed numbers, both switches on, sends recorded."""
    state = {"sent": [], "prefs": {}, "phones": list(PHONES), "timezones": {}, "lock": threading.Lock()}

    def send_text(phone, body):
        with state["lock"]:
            state["sent"].append((phone, body))
        return True

    monkeypatch.setattr(text_service, "is_text_configured", lambda: True)
    monkeypatch.setattr(text_service, "send_text", send_text)
    monkeypatch.setattr(
        text_recipients, "org_recipients_with_timezone",
        lambda org_id: [(phone, state["timezones"].get(phone)) for phone in state["phones"]],
    )
    def get_org_preference(org_id, key, default=None, strict=False):
        state["asked_strictly"] = state.get("asked_strictly", True) and strict
        if state.get("lookup_fails"):
            raise RuntimeError("database is away")
        return state["prefs"].get(key, default)

    monkeypatch.setattr(dispatcher, "get_org_preference", get_org_preference)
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
        # Nine accepted, and the stuck one still in flight: counted as reached,
        # because it may yet go through.
        assert dispatcher._send_texts("org-1", "hello") == len(PHONES)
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


def test_a_send_still_in_flight_when_time_runs_out_counts_as_reached(texting, monkeypatch):
    """It may yet be accepted. A caller that sends again when nobody was reached
    (the worth-a-look notice without Slack) must not text the same number twice."""
    monkeypatch.setattr(dispatcher, "_TEXT_BATCH_SECONDS", 0.3)
    texting["phones"] = PHONES[:1]
    stuck = threading.Event()
    monkeypatch.setattr(text_service, "send_text", lambda phone, body: stuck.wait(5) or True)
    try:
        assert dispatcher._send_texts("org-1", "hello") == 1
    finally:
        stuck.set()


def test_a_switch_that_cannot_be_read_sends_no_text(texting):
    """An organization that turned texts off must not get one because the lookup failed."""
    texting["lookup_fails"] = True
    incident = {"incident_id": "i1", "alert_title": "High CPU", "severity": "high", "aurora_summary": "Disk was full."}
    dispatcher._text_incident("org-1", "investigation_completed_text", incident)
    assert dispatcher.notify_worth_a_look("org-1", CANDIDATE) == 0
    assert dispatcher.worth_a_look_texts_wanted("org-1") is False
    assert texting["sent"] == []
    # Asked in the way that raises instead of answering with the default.
    assert texting["asked_strictly"] is True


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


# ---------------------------------------------------------------------------
# Quiet hours: the worth-a-look text keeps to each person's own daytime.
# ---------------------------------------------------------------------------


def _awake_in(*timezones):
    """A quiet-hours rule that lets through the people in *timezones* (None: nobody saved one)."""
    return lambda timezone_name: timezone_name in timezones


def test_the_worth_a_look_text_goes_only_to_people_for_whom_it_is_daytime(texting):
    texting["timezones"] = {PHONES[0]: "America/Los_Angeles", PHONES[1]: "Asia/Tokyo", PHONES[2]: "America/Los_Angeles"}
    awake = _awake_in("America/Los_Angeles")
    assert dispatcher.notify_worth_a_look("org-1", CANDIDATE, awake) == 2
    assert sorted(phone for phone, _body in texting["sent"]) == [PHONES[0], PHONES[2]]


def test_the_rule_is_asked_with_none_for_a_person_who_saved_no_timezone(texting):
    texting["phones"] = PHONES[:2]
    texting["timezones"] = {PHONES[0]: "Asia/Tokyo"}
    assert dispatcher.notify_worth_a_look("org-1", CANDIDATE, _awake_in(None)) == 1
    assert [phone for phone, _body in texting["sent"]] == [PHONES[1]]


def test_worth_a_look_texts_are_not_wanted_while_everyone_who_would_get_one_is_asleep(texting):
    texting["timezones"] = {phone: "Asia/Tokyo" for phone in PHONES}
    assert dispatcher.worth_a_look_texts_wanted("org-1", _awake_in("America/Los_Angeles")) is False
    assert dispatcher.worth_a_look_texts_wanted("org-1", _awake_in("Asia/Tokyo")) is True
    assert texting["sent"] == []


def test_a_finished_investigation_is_texted_at_any_hour(texting):
    """Quiet hours are for the notice that can wait. An incident text has none."""
    texting["timezones"] = {phone: "Asia/Tokyo" for phone in PHONES}
    incident = {"incident_id": "i1", "alert_title": "High CPU", "severity": "high", "aurora_summary": "Disk was full."}
    dispatcher._text_incident("org-1", "investigation_completed_text", incident)
    assert len(texting["sent"]) == len(PHONES)


def test_an_alert_is_kept_for_the_question_it_leads_to_when_it_was_sent(texting, monkeypatch):
    kept = {}
    monkeypatch.setattr(text_recipients, "find_sender", lambda phone: {"org_id": "org-1", "user_id": "u-" + phone[-1]})
    monkeypatch.setattr(text_recipients, "remember", lambda key, value, seconds: kept.update({key: (value, seconds)}))
    monkeypatch.setattr(text_service, "send_text", lambda phone, body: phone != PHONES[1])
    dispatcher.send_text_to_numbers(PHONES[:2], "older")
    dispatcher.send_text_to_numbers(PHONES[:2], "newer")
    assert kept == {text_recipients.notice_key({"org_id": "org-1", "user_id": "u-0"}, PHONES[0]): ("newer", 86400)}
