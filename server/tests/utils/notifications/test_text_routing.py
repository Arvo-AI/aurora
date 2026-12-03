"""Who gets the text about a finished investigation: with people to choose
between it waits for the routing run, goes only to the people that run chose,
once per number, and goes to everyone when no choice was made."""

import json
import types
from unittest.mock import MagicMock

import pytest

from chat.backend.agent.tools import text_routing_tool as tool
from utils.notifications import dispatcher, text_recipients, text_routing, text_service

INCIDENT = {"incident_id": "i1", "alert_title": "High CPU", "severity": "high", "aurora_summary": "Disk was full."}


def _person(user_id, name, phones, **more):
    return {
        "user_id": user_id, "name": name, "email": "%s@example.com" % user_id, "role": "editor",
        "github_login": "", "slack_team_id": "", "slack_user_id": "", "phones": list(phones), **more,
    }


ADA = _person("ada", "Ada", ["+14155550001"], github_login="ada-l", slack_team_id="T1", slack_user_id="U1")
GRACE = _person("grace", "Grace", ["+14155550002", "+14155550003"])
LINUS = _person("linus", "Linus", ["+14155550004"])
EVERY_NUMBER = sorted(ADA["phones"] + GRACE["phones"] + LINUS["phones"])


class FakeRedis:
    def __init__(self):
        self.data = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def get(self, key):
        return self.data.get(key)


@pytest.fixture
def texts(monkeypatch):
    """Texting set up, three people with four numbers, a Redis that remembers, sends recorded."""
    state = {"people": [ADA, GRACE, LINUS], "sent": [], "redis": FakeRedis(), "channels": {}}
    monkeypatch.setattr(text_recipients, "_redis", lambda: state["redis"])
    monkeypatch.setattr(text_recipients, "org_people", lambda org_id: [dict(p) for p in state["people"]])
    monkeypatch.setattr(
        text_recipients, "org_recipients_with_timezone",
        lambda org_id: [(phone, None) for person in state["people"] for phone in person["phones"]],
    )
    monkeypatch.setattr(text_service, "is_text_configured", lambda: True)
    monkeypatch.setattr(text_service, "send_text", lambda phone, body: state["sent"].append((phone, body)) or True)
    monkeypatch.setattr(text_routing, "_slack_channels", lambda user_id, people: state["channels"])
    monkeypatch.setattr(
        dispatcher, "get_org_preference", lambda org_id, key, default=None, strict=False: default,
    )
    state["numbers"] = lambda: sorted(phone for phone, _body in state["sent"])
    return state


# ---------------------------------------------------------------------------
# The held text
# ---------------------------------------------------------------------------


def test_the_text_goes_only_to_the_people_chosen(texts):
    assert text_routing.park("org-1", "i1", "Disk was full.") is True
    assert texts["sent"] == []

    answer = text_routing.text_people("i1", ["grace"])
    assert answer == {"status": "ok", "texted": ["Grace"], "numbers_reached": 2}
    assert texts["sent"] == [(phone, "Disk was full.") for phone in GRACE["phones"]]

    # The run is over: a choice was made, so nobody else is texted.
    text_routing.finish("i1")
    assert texts["numbers"]() == sorted(GRACE["phones"])


def test_a_number_gets_the_text_once(texts):
    text_routing.park("org-1", "i1", "body")
    text_routing.text_people("i1", ["ada", "ada", "grace"])
    assert text_routing.text_people("i1", ["grace", "linus"])["numbers_reached"] == 1
    assert texts["numbers"]() == EVERY_NUMBER


def test_an_id_that_is_not_on_the_list_sends_nothing(texts):
    text_routing.park("org-1", "i1", "body")
    answer = text_routing.text_people("i1", ["ada", "+14155550004", "nobody"])
    assert answer["unknown_ids"] == ["+14155550004", "nobody"]
    assert "error" in answer
    assert texts["sent"] == []

    # That was not a choice, so the end of the run still texts everyone.
    text_routing.finish("i1")
    assert texts["numbers"]() == EVERY_NUMBER


def test_choosing_nobody_is_a_choice(texts):
    text_routing.park("org-1", "i1", "body")
    assert text_routing.text_people("i1", []) == {"status": "ok", "texted": [], "numbers_reached": 0}
    text_routing.finish("i1")
    assert texts["sent"] == []


def test_a_run_that_never_chose_texts_everyone_once(texts):
    text_routing.park("org-1", "i1", "body")
    text_routing.finish("i1")
    assert texts["numbers"]() == EVERY_NUMBER
    # The end of the task and the sweep for dead workers may both get here.
    text_routing.finish("i1")
    assert texts["numbers"]() == EVERY_NUMBER


def test_one_person_is_not_a_choice(texts):
    texts["people"] = [GRACE]
    assert text_routing.park("org-1", "i1", "body") is False
    assert texts["redis"].data == {}


def test_a_text_that_cannot_be_held_is_not_parked(texts, monkeypatch):
    monkeypatch.setattr(text_recipients, "_redis", lambda: None)
    assert text_routing.park("org-1", "i1", "body") is False
    assert text_routing.is_parked("i1") is False


def test_nothing_happens_for_an_incident_with_no_held_text(texts):
    assert "error" in text_routing.text_people("i2", ["ada"])
    assert text_routing.people_for("i2", "u1") is None
    text_routing.finish("i2")
    text_routing.finish(None)
    assert texts["sent"] == []


def test_an_incident_that_concludes_again_is_texted_again(texts):
    text_routing.park("org-1", "i1", "first")
    text_routing.text_people("i1", ["ada"])
    text_routing.park("org-1", "i1", "second")
    text_routing.text_people("i1", ["ada"])
    assert texts["sent"] == [(ADA["phones"][0], "first"), (ADA["phones"][0], "second")]


def test_the_run_sees_people_and_never_their_numbers(texts):
    texts["channels"] = {"ada": ["#payments"]}
    text_routing.park("org-1", "i1", "body")
    people = text_routing.people_for("i1", "u1")
    assert people[0] == {
        "id": "ada", "name": "Ada", "email": "ada@example.com", "role": "editor",
        "github_login": "ada-l", "slack_channels": ["#payments"],
    }
    assert [person["id"] for person in people] == ["ada", "grace", "linus"]
    assert "+1415" not in json.dumps(people)


# ---------------------------------------------------------------------------
# Slack: the people in the channel that owns the service
# ---------------------------------------------------------------------------


class FakeSlack:
    team_id = "T1"

    def __init__(self):
        self.calls = []

    def _make_request(self, method, endpoint, params):
        self.calls.append((endpoint, dict(params)))
        if endpoint == "users.lookupByEmail":
            if params["email"] == "grace@example.com":
                return {"ok": True, "user": {"id": "U2"}}
            raise ValueError("users_not_found")
        members = {"C1": ["U1", "U2", "U9"], "C2": ["U2"]}[params["channel"]]
        if params["channel"] == "C1" and "cursor" not in params:
            return {"members": members[:1], "response_metadata": {"next_cursor": "more"}}
        return {"members": members[1:] if params["channel"] == "C1" else members}


@pytest.fixture
def slack(monkeypatch):
    client = FakeSlack()
    monkeypatch.setattr("chat.backend.agent.tools.slack_tool.is_slack_connected", lambda user_id: True)
    monkeypatch.setattr("connectors.slack_connector.client.get_slack_client_for_user", lambda user_id: client)
    monkeypatch.setattr(
        "services.channels.registry.get_connected_channels",
        lambda user_id, provider: [
            {"channel_id": "C1", "channel_name": "payments"}, {"channel_id": "C2", "channel_name": "web"},
        ],
    )
    return client


def test_each_person_is_listed_with_the_active_channels_they_are_in(slack):
    channels = text_routing._slack_channels("u1", [ADA, GRACE, LINUS])
    assert channels == {"ada": ["#payments"], "grace": ["#payments", "#web"]}
    looked_up = [params["email"] for endpoint, params in slack.calls if endpoint == "users.lookupByEmail"]
    # Ada signed in with Slack, so only the other two are looked up by email.
    assert looked_up == ["grace@example.com", "linus@example.com"]


def test_a_slack_identity_from_another_workspace_is_not_trusted(slack):
    elsewhere = dict(ADA, slack_team_id="T-other")
    assert text_routing._slack_channels("u1", [elsewhere]) == {}


def test_slack_not_answering_leaves_the_channels_out(slack, monkeypatch):
    monkeypatch.setattr(slack, "_make_request", MagicMock(side_effect=ValueError("ratelimited")))
    assert text_routing._slack_channels("u1", [ADA, GRACE]) == {}


# ---------------------------------------------------------------------------
# The dispatcher: hold the text, start the run, never lose the text
# ---------------------------------------------------------------------------


@pytest.fixture
def completed(texts, monkeypatch):
    """notify_investigation_completed with every other channel off and the routing run recorded."""
    from utils.notifications import team_routing

    run = MagicMock(return_value=True)
    monkeypatch.setattr(team_routing, "trigger_team_routing_agent", run)
    monkeypatch.setattr(dispatcher, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda incident_id, user_id: dict(INCIDENT))
    monkeypatch.setattr(dispatcher, "get_user_preference", lambda user_id, key, default=None: default)
    for channel in ("slack", "teams", "google_chat"):
        monkeypatch.setattr(dispatcher, "_has_%s_connected" % channel, lambda user_id: False)
    return run


def test_with_people_to_choose_between_the_text_waits_for_the_routing_run(completed, texts):
    dispatcher.notify_investigation_completed("u1", "i1")
    assert texts["sent"] == []
    completed.assert_called_once_with("u1", INCIDENT, text_people=True, laptop_people=False)

    text_routing.text_people("i1", ["linus"])
    assert len(texts["sent"]) == 1
    assert texts["sent"][0][0] == LINUS["phones"][0]
    assert "Disk was full." in texts["sent"][0][1]


@pytest.mark.parametrize("outcome", [False, RuntimeError("no worker")])
def test_a_routing_run_that_does_not_start_texts_everyone(completed, texts, outcome):
    completed.side_effect = [outcome]
    dispatcher.notify_investigation_completed("u1", "i1")
    assert texts["numbers"]() == EVERY_NUMBER


def test_one_person_is_texted_at_once_and_no_run_starts_for_it(completed, texts):
    texts["people"] = [GRACE]
    dispatcher.notify_investigation_completed("u1", "i1")
    assert texts["numbers"]() == sorted(GRACE["phones"])
    completed.assert_not_called()


def test_texts_switched_off_hold_nothing(completed, texts, monkeypatch):
    monkeypatch.setattr(
        dispatcher, "get_org_preference",
        lambda org_id, key, default=None, strict=False: False if key == "rca_text_notifications" else default,
    )
    dispatcher.notify_investigation_completed("u1", "i1")
    assert texts["sent"] == []
    assert text_routing.is_parked("i1") is False
    completed.assert_not_called()


@pytest.mark.parametrize("more", [{"refresh_only": True}, {}])
def test_no_text_is_held_for_a_refresh_or_an_unfinished_report(completed, texts, monkeypatch, more):
    if not more:
        monkeypatch.setattr(
            dispatcher, "_get_incident_data",
            lambda incident_id, user_id: dict(INCIDENT, unfinished_reason="time_limit"),
        )
    dispatcher.notify_investigation_completed("u1", "i1", **more)
    assert texts["sent"] == []
    assert text_routing.is_parked("i1") is False
    completed.assert_not_called()


# ---------------------------------------------------------------------------
# The run's two tools
# ---------------------------------------------------------------------------


def _state(source="team_routing", incident_id="i1"):
    return types.SimpleNamespace(trigger_metadata={"source": source, "incident_id": incident_id})


def test_the_tools_belong_to_the_run_the_text_is_held_for(texts):
    assert tool.routing_incident_id(_state()) is None  # nothing held yet
    text_routing.park("org-1", "i1", "body")
    assert tool.routing_incident_id(_state()) == "i1"
    assert tool.routing_incident_id(_state(source="slack")) is None
    assert tool.routing_incident_id(_state(incident_id="i2")) is None
    assert tool.routing_incident_id(_state(incident_id=None)) is None
    assert tool.routing_incident_id(None) is None


def test_outside_that_run_the_tools_do_nothing(texts, monkeypatch):
    text_routing.park("org-1", "i1", "body")
    monkeypatch.setattr(tool, "_incident_id", lambda: None)
    assert "error" in json.loads(tool.list_text_recipients(user_id="u1"))
    assert "error" in json.loads(tool.text_incident_report(people=["ada"], user_id="u1"))
    assert "error" in json.loads(tool.text_incident_report(people=["ada"]))
    assert texts["sent"] == []


def test_the_run_lists_the_people_and_texts_the_ones_it_names(texts, monkeypatch):
    text_routing.park("org-1", "i1", "body")
    monkeypatch.setattr(tool, "_incident_id", lambda: "i1")
    listed = json.loads(tool.list_text_recipients(user_id="u1"))
    assert listed["total"] == 3
    assert "+1415" not in json.dumps(listed)

    answer = json.loads(tool.text_incident_report(people=["ada"], user_id="u1"))
    assert answer["texted"] == ["Ada"]
    assert texts["numbers"]() == ADA["phones"]
    assert "error" in json.loads(tool.text_incident_report(people="ada", user_id="u1"))


def test_the_text_tool_is_a_write_tool():
    from chat.backend.agent.access.mode_access_controller import ModeAccessController

    assert "text_incident_report" in ModeAccessController.WRITE_TOOLS_BLOCKED_IN_ASK_MODE
