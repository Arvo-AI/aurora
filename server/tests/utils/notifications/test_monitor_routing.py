"""DEV-1881 step 3: a monitor's incident reaches the team that owns the broken thing.

The routing run is told which monitor opened the incident, falls back to the main
incidents channel, and mentions up to three people. What it says about the person
who made the monitor follows that monitor's option. Every other prompt is unchanged
(the golden test in test_team_routing.py).
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from chat.backend.agent.tools import slack_tool
from tests.utils.notifications.slack_fakes import standalone_incident
from utils.notifications import notified, team_routing as tr

SLACK = tr.SPECS["slack"]
TEAMS = tr.SPECS["teams"]


def _monitor(notify_maker=False, maker_told=None):
    return {"action_id": "a1", "name": "Orders DB disk", "instructions": "Watch the orders database disk. " * 40,
            "maker_id": "maker-1", "maker_name": "Sam Lee", "maker_email": "sam@example.com",
            "maker_slack_team_id": "T1", "maker_slack_user_id": "U1", "notify_maker": notify_maker,
            # What the dispatcher adds: whether the cause reached the maker by direct message.
            "maker_told": notify_maker if maker_told is None else maker_told}


def _incident(monitor):
    return {**standalone_incident(source_type="chat"), "service": "unknown", "monitor": monitor}


# --- the prompt ------------------------------------------------------------------------------------

def test_a_monitors_incident_carries_the_monitor_block():
    prompt = tr._build_prompt(_incident(_monitor()), "", [SLACK], incidents_channel="C-INC")
    assert "<<MONITOR>>\nname: Orders DB disk\nwatches: " in prompt
    assert "made by: Sam Lee\n<<END_MONITOR>>\nOne of Aurora's own monitors opened this incident." in prompt
    watches = prompt.split("watches: ")[1].split("\n")[0]
    assert len(watches) == 600
    assert prompt.index("<<END_CONCLUSION>>") < prompt.index("<<MONITOR>>")


def test_the_three_slack_strings_change_for_a_monitor():
    plain = tr._build_prompt(standalone_incident(source_type="chat"), "", [SLACK])
    prompt = tr._build_prompt(_incident(_monitor()), "", [SLACK], incidents_channel="C-INC")
    assert "post NOTHING and stop" in plain
    assert "post NOTHING and stop" not in prompt
    assert "If no team channel is relevant, use the main incidents channel (C-INC). " in prompt
    assert "Post nothing only when the memory says to stay quiet." in prompt
    assert "Never create a substitute top-level alert" not in prompt
    assert "No provider alert exists for this incident, so there is nothing to reply under." in prompt
    assert "5. In the message, mention the people who should act" in prompt
    assert "at most 3." in prompt
    assert '"monitor <name> -> #<channel>"' in prompt
    assert "5. In the message" not in plain


def test_without_an_incidents_channel_the_fallback_names_none():
    prompt = tr._build_prompt(_incident(_monitor()), "", [SLACK])
    assert "use the main incidents channel. It is only a fallback" in prompt


def test_what_it_says_of_the_maker_follows_the_monitors_option():
    off = tr._build_prompt(_incident(_monitor(notify_maker=False)), "", [SLACK], text_people=True,
                           laptop_people=True)
    on = tr._build_prompt(_incident(_monitor(notify_maker=True)), "", [SLACK], text_people=True,
                          laptop_people=True)
    sent = "has already been sent the conclusion directly."
    assert sent in on
    assert sent not in off
    assert "Do not mention the person who made the monitor" in on
    assert "Do not mention the person who made the monitor" not in off
    # The option is a Slack message: who gets the text or the laptop notice is chosen as for any incident.
    assert on.count(tr._TEXT_SECTION) == 1
    assert on.count(tr._LAPTOP_SECTION) == 1
    assert "Always include the person who made the monitor" not in on


def test_a_maker_the_cause_did_not_reach_may_be_mentioned():
    prompt = tr._build_prompt(_incident(_monitor(notify_maker=True, maker_told=False)), "", [SLACK])
    assert "Do not mention the person who made the monitor" not in prompt
    assert "has already been sent the conclusion directly." not in prompt


def test_teams_keeps_its_own_section_for_a_monitors_incident():
    prompt = tr._build_prompt(_incident(_monitor()), "", [TEAMS])
    plain = tr._build_prompt(standalone_incident(source_type="chat"), "", [TEAMS])
    start = "\n\nIMPORTANT"
    assert prompt[prompt.index(start):] == plain[plain.index(start):]


def _dispatch(incident, incidents_channel="C-INC"):
    with patch("chat.backend.agent.tools.slack_tool.is_slack_connected", return_value=True), \
         patch("chat.backend.agent.tools.teams_tool.is_teams_connected", return_value=False), \
         patch("services.memory.incident_index.read_index", return_value=""), \
         patch.object(tr, "_incidents_channel", return_value=incidents_channel), \
         patch("chat.background.task.create_background_chat_session", return_value="sess-1"), \
         patch("chat.background.task.is_background_chat_allowed", return_value=True), \
         patch("chat.background.task.run_background_chat") as run_mock:
        assert tr.trigger_team_routing_agent("u1", incident) is True
    return run_mock.delay.call_args.kwargs


def test_the_run_is_marked_and_its_rail_sees_the_monitor():
    kwargs = _dispatch(_incident(_monitor()))
    assert kwargs["trigger_metadata"]["monitor"] is True
    rail = kwargs["rail_text"]
    assert "Orders DB disk" in rail
    assert "Sam Lee" in rail
    assert "Watch the orders database disk." in rail
    assert "(C-INC)" in kwargs["initial_message"]


def test_any_other_incident_dispatches_as_today():
    kwargs = _dispatch(standalone_incident(source_type="chat"))
    assert "monitor" not in kwargs["trigger_metadata"]
    assert "<<MONITOR>>" not in kwargs["initial_message"]


# --- the post tool ---------------------------------------------------------------------------------

class FakeClient:
    def __init__(self):
        self.sent = []

    def send_message(self, channel, text, thread_ts=None):
        self.sent.append((channel, text))
        return {"ok": True, "ts": "9.1"}


@pytest.fixture
def posting(monkeypatch):
    state = {"trigger": {}, "client": FakeClient(), "records": []}
    import utils.cloud.cloud_utils as cloud_utils

    monkeypatch.setattr(cloud_utils, "get_state_context", lambda: SimpleNamespace(trigger_metadata=state["trigger"]))
    monkeypatch.setattr(slack_tool, "_is_member_channel", lambda user_id, channel_id: True)
    monkeypatch.setattr(slack_tool, "get_slack_client_for_user", lambda user_id: state["client"])
    import utils.auth.stateless_auth as stateless_auth
    monkeypatch.setattr(stateless_auth, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(notified, "add", lambda org_id, incident_id, entry: state["records"].append(
        (incident_id, entry)) or True)
    return state


MONITOR_RUN = {"source": "team_routing", "incident_id": "inc-1", "monitor": True}
OTHER_RUN = {"source": "team_routing", "incident_id": "inc-2"}


@pytest.mark.parametrize("text", ["<!channel> orders db is full", "<!here|here> look", "<!everyone>"])
def test_a_monitors_routing_run_may_not_broadcast(posting, text):
    posting["trigger"] = MONITOR_RUN
    answer = json.loads(slack_tool.post_slack_message("C1", text, user_id="u1"))
    assert answer["error"] == "Broadcast mentions are not allowed here. Mention the people who should act, at most 3."
    assert posting["client"].sent == []


def test_a_monitors_routing_run_may_mention_three_people_not_four(posting):
    posting["trigger"] = MONITOR_RUN
    four = json.loads(slack_tool.post_slack_message("C1", "<@U1> <@U2> <@U3|c> <@W4> the disk is full", user_id="u1"))
    assert four["error"] == "At most 3 people can be mentioned. You mentioned 4."
    three = json.loads(slack_tool.post_slack_message("C1", "<@U1> <@U2> <@U3> <@U1> the disk is full", user_id="u1"))
    assert three["status"] == "posted"


def test_a_monitors_routing_run_may_mention_one_group_apart_from_the_people(posting):
    posting["trigger"] = MONITOR_RUN
    one = json.loads(slack_tool.post_slack_message(
        "C1", "<!subteam^S1|@dba-team> <@U1> <@U2> <@U3> the disk is full", user_id="u1"))
    assert one["status"] == "posted"
    assert posting["records"][-1][1]["people"] == ["S1", "U1", "U2", "U3"]
    two = json.loads(slack_tool.post_slack_message("C1", "<!subteam^S1> <!subteam^S2> the disk is full", user_id="u1"))
    assert two["error"] == "At most one Slack group can be mentioned. You mentioned 2."


def test_the_prompt_tells_the_run_about_groups():
    prompt = tr._build_prompt(_incident(_monitor()), "", [SLACK])
    assert "The rule may name a Slack group: then mention the group, taken from list_slack_user_groups" in prompt


@pytest.mark.parametrize("trigger", [OTHER_RUN, {}])
def test_every_other_run_posts_as_today(posting, trigger):
    posting["trigger"] = trigger
    answer = json.loads(slack_tool.post_slack_message("C1", "<!here> <@U1> <@U2> <@U3> <@U4>", user_id="u1"))
    assert answer["status"] == "posted"


def test_a_routing_post_is_recorded_with_who_it_mentions(posting):
    posting["trigger"] = MONITOR_RUN
    slack_tool.post_slack_message("C1", "<@U2> <@U1|ada> the disk is full", user_id="u1")
    assert posting["records"] == [("inc-1", {"via": "slack", "kind": "cause", "channel_id": "C1", "ts": "9.1",
                                             "people": ["U1", "U2"], "by": "routing"})]


def test_a_post_outside_a_routing_run_is_not_recorded(posting):
    slack_tool.post_slack_message("C1", "hello", user_id="u1")
    assert posting["records"] == []


# --- texts and laptops are recorded ----------------------------------------------------------------

def test_a_routed_text_and_one_sent_to_everyone_are_recorded(monkeypatch):
    from utils.notifications import text_routing

    records = []
    monkeypatch.setattr(notified, "add", lambda org_id, incident_id, entry: records.append(entry) or True)
    people = [{"user_id": "p1", "name": "A", "email": "a@x", "phones": ["+1"]},
              {"user_id": "p2", "name": "B", "email": "b@x", "phones": ["+2"]}]
    monkeypatch.setattr(text_routing, "_parked", lambda incident_id: {"org_id": "org-1", "round": "r", "body": "b"})
    monkeypatch.setattr(text_routing.store, "org_people", lambda org_id: people)
    monkeypatch.setattr(text_routing.store, "remember", lambda *a: None)
    monkeypatch.setattr(text_routing.store, "recall", lambda key: None)
    monkeypatch.setattr(text_routing, "_send", lambda incident_id, parked, chosen: len(chosen))

    text_routing.text_people("inc-1", ["p2"])
    text_routing.finish("inc-1")
    assert [(e["via"], e["people"], e["by"]) for e in records] == \
        [("text", ["p2"], "routing"), ("text", ["p1", "p2"], "code")]


def test_a_text_nobody_received_is_not_recorded(monkeypatch):
    from utils.notifications import text_routing

    records = []
    monkeypatch.setattr(notified, "add", lambda org_id, incident_id, entry: records.append(entry) or True)
    monkeypatch.setattr(text_routing, "_parked", lambda incident_id: {"org_id": "org-1", "round": "r", "body": "b"})
    monkeypatch.setattr(text_routing.store, "org_people",
                        lambda org_id: [{"user_id": "p1", "name": "A", "email": "", "phones": ["+1"]}])
    monkeypatch.setattr(text_routing.store, "remember", lambda *a: None)
    monkeypatch.setattr(text_routing, "_send", lambda *a: 0)
    text_routing.text_people("inc-1", ["p1"])
    assert records == []


def test_the_direct_text_is_recorded(monkeypatch):
    from utils.notifications import dispatcher, text_recipients, text_service

    records = []
    monkeypatch.setattr(notified, "add", lambda org_id, incident_id, entry: records.append(entry) or True)
    monkeypatch.setattr(dispatcher, "_texts_on", lambda org_id, also=None: True)
    monkeypatch.setattr(dispatcher, "_send_texts", lambda org_id, body: 2)
    monkeypatch.setattr(text_service, "is_text_configured", lambda: False)
    monkeypatch.setattr(text_recipients, "org_people", lambda org_id: [{"user_id": "p1"}, {"user_id": "p2"}])
    dispatcher._text_incident("org-1", "investigation_completed_text",
                              {"incident_id": "inc-1", "alert_title": "x", "aurora_summary": "y"}, choose=True)
    assert records == [{"via": "text", "kind": "cause", "people": ["p1", "p2"], "by": "code"}]


def test_the_laptops_chosen_are_recorded(monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from services.laptop import finding_routes

    records = []
    monkeypatch.setattr(notified, "add", lambda org_id, incident_id, entry: records.append(entry) or True)
    cur = MagicMock()
    cur.rowcount = 1

    @contextmanager
    def cursor(user_id, org_id=None):
        yield cur
    monkeypatch.setattr(finding_routes, "_cursor", cursor)
    monkeypatch.setattr(finding_routes, "_open_org", lambda cur, incident_id: "org-1")
    monkeypatch.setattr(finding_routes, "_people", lambda cur, org_id: [
        {"user_id": "p1", "name": "A", "email": ""}, {"user_id": "p2", "name": "B", "email": ""}])

    finding_routes.choose("inc-1", "u1", ["p1"])
    finding_routes.finish("u1", "inc-1")
    assert [(e["via"], e["people"], e["by"]) for e in records] == \
        [("laptop", ["p1"], "routing"), ("laptop", ["p1", "p2"], "code")]


# --- user groups -----------------------------------------------------------------------------------

class GroupsClient:
    def __init__(self, answer=None, error=None):
        self.answer, self.error = answer, error

    def _make_request(self, method, endpoint, data):
        assert (method, endpoint) == ("GET", "usergroups.list")
        if self.error:
            raise slack_tool.SlackAPIError(self.error)
        return self.answer


def test_the_groups_come_with_their_mention_token(monkeypatch):
    client = GroupsClient({"ok": True, "usergroups": [
        {"id": "S1", "handle": "dba-team", "name": "DBAs", "description": "Database on call"},
        {"id": "S2", "handle": "old-team", "name": "Old", "description": "", "date_delete": 1700000000},
    ]})
    monkeypatch.setattr(slack_tool, "get_slack_client_for_user", lambda user_id: client)
    answer = json.loads(slack_tool.list_slack_user_groups(user_id="u1"))
    assert answer == {"status": "ok", "groups": [
        {"handle": "dba-team", "name": "DBAs", "description": "Database on call", "mention": "<!subteam^S1>"}]}


def test_a_workspace_without_the_scope_gets_no_groups_and_a_note(monkeypatch):
    monkeypatch.setattr(slack_tool, "get_slack_client_for_user", lambda user_id: GroupsClient(error="missing_scope"))
    answer = json.loads(slack_tool.list_slack_user_groups(user_id="u1"))
    assert answer == {"status": "ok", "groups": [], "note": "Groups are not available in this workspace."}


def test_any_other_slack_error_is_reported(monkeypatch):
    monkeypatch.setattr(slack_tool, "get_slack_client_for_user", lambda user_id: GroupsClient(error="ratelimited"))
    assert "error" in json.loads(slack_tool.list_slack_user_groups(user_id="u1"))


def test_the_scope_is_asked_for():
    from connectors.slack_connector.oauth import SLACK_SCOPES

    assert "usergroups:read" in SLACK_SCOPES


@pytest.mark.parametrize("endpoint, error, logged", [
    ("usergroups.list", "missing_scope", False),
    # A maker who is not in the workspace is the usual case, not a fault.
    ("users.lookupByEmail", "users_not_found", False),
    ("users.lookupByEmail", "invalid_auth", True),
])
def test_expected_slack_answers_are_not_logged_as_errors(endpoint, error, logged, caplog):
    from connectors.slack_connector.client import SlackAPIError, SlackClient

    client = SlackClient.__new__(SlackClient)
    with caplog.at_level(logging.ERROR, logger="connectors.slack_connector.client"):
        with pytest.raises(SlackAPIError):
            client._validate_response({"ok": False, "error": error}, endpoint)
    assert bool(caplog.records) is logged


def test_the_fallback_channel_is_not_taken_as_who_owns_the_service():
    prompt = tr._build_prompt(_incident(_monitor()), "", [SLACK], text_people=True, laptop_people=True)
    assert "only a fallback: it says nothing about who owns the service" in prompt
