"""DEV-1881 step 2: who is told when a monitor finds a problem, by code.

The incidents channel when the org turned that on; the person who set up the
monitor as its option says; one failed message never stops another.
"""

from unittest.mock import MagicMock

import pytest

from routes.actions import actions_routes
from services.actions.monitor_verdict import NOTIFY_CAUSE, NOTIFY_FOUND_AND_CAUSE
from utils.notifications import dispatcher, monitor_notice

INCIDENT = "22222222-2222-2222-2222-222222222222"


def _monitor(notify_maker="", name="Orders DB disk"):
    return {"action_id": "a1", "name": name, "instructions": "Watch the orders database",
            "maker_id": "maker-1", "maker_name": "Sam Lee", "maker_email": "sam@example.com",
            "maker_slack_team_id": "T1", "maker_slack_user_id": "U1", "notify_maker": notify_maker}


class FakeClient:
    def __init__(self, fail_on=()):
        self.sent = []
        self.fail_on = set(fail_on)

    def send_message(self, channel, text, **_):
        if channel in self.fail_on:
            raise ValueError("Slack said no")
        self.sent.append((channel, text))
        return {"ok": True, "channel": "D1" if channel == "U1" else channel, "ts": "1.%d" % len(self.sent)}


@pytest.fixture
def world(monkeypatch):
    """A monitor's incident, Slack connected, the incidents channel C-INC, the found post turned on."""
    import connectors.slack_connector.client as slack_client
    import utils.notifications.slack_notification_service as sns
    import utils.notifications.text_routing as text_routing

    state = {"monitor": _monitor(), "client": FakeClient(), "prefs": {monitor_notice.FOUND_PREFERENCE: True},
             "slack_id": "U1"}
    monkeypatch.setattr(monitor_notice, "_lookup", lambda user_id, incident_id: ("org-1", state["monitor"]))
    monkeypatch.setattr(slack_client, "get_slack_client_for_user", lambda user_id: state["client"])
    monkeypatch.setattr(sns, "_get_incidents_channel_id", lambda user_id, client: "C-INC")
    monkeypatch.setattr(text_routing, "_slack_id", lambda client, person: state["slack_id"])
    def preference(org_id, key, default=None, strict=False):
        if state["prefs"] is None:
            raise RuntimeError("database down")
        return state["prefs"].get(key, default)
    monkeypatch.setattr(monitor_notice, "get_org_preference", preference)
    monkeypatch.setenv("FRONTEND_URL", "https://aurora.example.com")
    return state


# --- when the problem is found ---------------------------------------------------------------------

def test_the_found_post_is_off_unless_the_org_turned_it_on(world):
    world["prefs"] = {}
    monitor_notice.found("u1", INCIDENT, "disk is 97% full.")
    assert world["client"].sent == []


def test_the_incidents_channel_is_told_who_set_it_up_and_the_maker_is_not_messaged_by_default(world):
    monitor_notice.found("u1", INCIDENT, "disk is 97% full.")
    [(channel, text)] = world["client"].sent
    assert channel == "C-INC"
    assert text == ("Monitor *Orders DB disk* found a problem: disk is 97% full.\n"
                    "Set up by Sam Lee. Aurora is investigating. "
                    "<https://aurora.example.com/incidents/" + INCIDENT + "|Follow the investigation>")


def test_a_maker_with_no_name_reads_as_someone(world):
    world["monitor"] = {**_monitor(), "maker_name": ""}
    monitor_notice.found("u1", INCIDENT, "slow.")
    assert "Set up by someone." in world["client"].sent[0][1]


def test_the_maker_is_messaged_when_the_problem_is_found_only_if_they_asked_for_that(world):
    world["monitor"] = _monitor(notify_maker=NOTIFY_CAUSE)
    monitor_notice.found("u1", INCIDENT, "disk is 97% full.")
    assert [c for c, _ in world["client"].sent] == ["C-INC"]
    world["client"] = FakeClient()
    world["monitor"] = _monitor(notify_maker=NOTIFY_FOUND_AND_CAUSE)
    monitor_notice.found("u1", INCIDENT, "disk is 97% full.")
    assert [c for c, _ in world["client"].sent] == ["C-INC", "U1"]
    dm = world["client"].sent[1][1]
    assert dm.startswith("Your monitor *Orders DB disk* found a problem: disk is 97% full.\n")
    assert "The root cause analysis will be posted here when it finishes." in dm


def test_an_org_that_only_wants_the_rca_gets_no_channel_post(world):
    world["prefs"][monitor_notice.FOUND_PREFERENCE] = False
    world["monitor"] = _monitor(notify_maker=NOTIFY_FOUND_AND_CAUSE)
    monitor_notice.found("u1", INCIDENT, "slow.")
    assert [c for c, _ in world["client"].sent] == ["U1"]


def test_an_unreadable_switch_skips_the_channel_post_but_not_the_makers_message(world):
    world["prefs"] = None
    world["monitor"] = _monitor(notify_maker=NOTIFY_FOUND_AND_CAUSE)
    monitor_notice.found("u1", INCIDENT, "the disk is full.")
    assert [channel for channel, _ in world["client"].sent] == ["U1"]


def test_names_and_summaries_cannot_mention_anyone(world):
    world["monitor"] = _monitor(name="<!channel> db")
    monitor_notice.found("u1", INCIDENT, "see <!here> & <https://evil.example|this>")
    text = world["client"].sent[0][1]
    assert "<!channel>" not in text
    assert "<!here>" not in text
    assert "<https://evil" not in text
    assert "&lt;!channel&gt;" in text
    assert "&amp;" in text


def test_without_a_summary_the_line_still_reads(world):
    monitor_notice.found("u1", INCIDENT, None)
    assert world["client"].sent[0][1].startswith("Monitor *Orders DB disk* found a problem.\nSet up by Sam Lee.")


def test_without_frontend_url_the_link_is_left_out(world, monkeypatch):
    monkeypatch.delenv("FRONTEND_URL")
    monitor_notice.found("u1", INCIDENT, "slow.")
    assert "Follow the investigation" not in world["client"].sent[0][1]


def test_one_failed_message_never_stops_the_other(world):
    world["monitor"] = _monitor(notify_maker=NOTIFY_FOUND_AND_CAUSE)
    world["client"] = FakeClient(fail_on={"C-INC"})
    monitor_notice.found("u1", INCIDENT, "slow.")
    assert [c for c, _ in world["client"].sent] == ["U1"]


def test_a_maker_with_no_slack_account_gets_nothing_and_nothing_breaks(world):
    world["monitor"] = _monitor(notify_maker=NOTIFY_FOUND_AND_CAUSE)
    world["slack_id"] = None
    monitor_notice.found("u1", INCIDENT, "slow.")
    assert [c for c, _ in world["client"].sent] == ["C-INC"]


def test_nothing_is_sent_without_slack_or_for_an_incident_no_monitor_opened(world, monkeypatch):
    import connectors.slack_connector.client as slack_client

    monkeypatch.setattr(slack_client, "get_slack_client_for_user", lambda user_id: None)
    monitor_notice.found("u1", INCIDENT, "slow.")
    world["monitor"] = None
    monitor_notice.found("u1", INCIDENT, "slow.")
    assert world["client"].sent == []


def test_found_never_raises(world, monkeypatch):
    def broken(user_id, incident_id):
        raise RuntimeError("db down")
    monkeypatch.setattr(monitor_notice, "_lookup", broken)
    monitor_notice.found("u1", INCIDENT, "slow.")


# --- when the cause is known -----------------------------------------------------------------------

def _incident(monitor):
    return {"incident_id": INCIDENT, "alert_title": "Aurora monitor: Orders DB disk: full", "severity": "medium",
            "service": "unknown", "aurora_summary": "The WAL archive filled the disk.", "monitor": monitor}


@pytest.mark.parametrize("option", [NOTIFY_CAUSE, NOTIFY_FOUND_AND_CAUSE])
def test_the_maker_is_sent_the_cause_short_with_a_link(world, option):
    incident = {**_incident(_monitor(notify_maker=option)),
                "aurora_summary": "Orders DB disk hit 97% [1].\n\nRoot cause: The WAL archive filled the disk "
                                  "[2, 3].\n\nCheckout failed for 10 minutes.\n\n## Ruled Out\n- traffic"}
    assert monitor_notice.concluded("u1", incident) is True
    [(channel, text)] = world["client"].sent
    assert channel == "U1"
    assert text == ("Your monitor *Orders DB disk*: the root cause is known.\n"
                    "The WAL archive filled the disk. "
                    "<https://aurora.example.com/incidents/" + INCIDENT + "|Read the root cause analysis>")


def test_a_continued_rca_tells_the_maker_it_was_updated(world):
    incident = {**_incident(_monitor(notify_maker=NOTIFY_CAUSE)), "continuations": [{"id": "c1"}]}
    assert monitor_notice.concluded("u1", incident) is True
    assert world["client"].sent[0][1].startswith("Your monitor *Orders DB disk*: the RCA was updated:\n")


def test_a_long_cause_is_cut(world):
    incident = {**_incident(_monitor(notify_maker=NOTIFY_CAUSE)), "aurora_summary": "word " * 200}
    monitor_notice.concluded("u1", incident)
    cause = world["client"].sent[0][1].split("\n")[1].split(" <https")[0]
    assert len(cause) <= 300
    assert cause.endswith("...")


def test_the_cause_is_not_sent_when_the_option_is_off_or_no_monitor_opened_it(world):
    assert monitor_notice.concluded("u1", _incident(_monitor())) is False
    assert monitor_notice.concluded("u1", _incident(None)) is False
    assert world["client"].sent == []


def test_a_maker_the_cause_did_not_reach_is_not_counted_as_told(world):
    world["slack_id"] = None
    assert monitor_notice.concluded("u1", _incident(_monitor(notify_maker=NOTIFY_CAUSE))) is False
    world["slack_id"] = "U1"
    world["client"] = FakeClient(fail_on={"U1"})
    assert monitor_notice.concluded("u1", _incident(_monitor(notify_maker=NOTIFY_CAUSE))) is False


@pytest.fixture
def completing(monkeypatch):
    """notify_investigation_completed for a monitor's incident, with every other path quiet."""
    calls = {"routing": 0, "concluded": []}
    incident = _incident(_monitor(notify_maker=NOTIFY_FOUND_AND_CAUSE))
    monkeypatch.setattr(dispatcher, "get_org_id_for_user", lambda user_id: "org-1")
    monkeypatch.setattr(dispatcher, "_get_incident_data", lambda incident_id, user_id: dict(incident))
    monkeypatch.setattr(dispatcher, "get_org_preference", lambda org_id, key, default=None, **k: False)
    monkeypatch.setattr(dispatcher, "_text_incident", lambda *a, **k: False)
    monkeypatch.setattr(dispatcher, "_hold_laptop_finding", lambda *a: False)
    monkeypatch.setattr(dispatcher, "_has_slack_connected", lambda user_id: True)
    monkeypatch.setattr(dispatcher, "_has_teams_connected", lambda user_id: False)
    monkeypatch.setattr(dispatcher, "_has_google_chat_connected", lambda user_id: False)
    monkeypatch.setattr(dispatcher, "_finish_continue_notice", lambda *a: None)
    import utils.notifications.team_routing as team_routing

    def route(user_id, incident_data, *a, **k):
        calls["routing"] += 1
        calls["routed"] = incident_data
        return True
    monkeypatch.setattr(team_routing, "trigger_team_routing_agent", route)
    return calls


@pytest.mark.parametrize("told", [True, False])
def test_the_dispatcher_sends_the_cause_to_the_maker_and_tells_routing_whether_it_arrived(
        completing, monkeypatch, told):
    monkeypatch.setattr(monitor_notice, "concluded",
                        lambda user_id, data: completing["concluded"].append(data["incident_id"]) or told)
    dispatcher.notify_investigation_completed("u1", INCIDENT)
    assert completing["concluded"] == [INCIDENT]
    assert completing["routing"] == 1
    assert completing["routed"]["monitor"]["maker_told"] is told


def test_a_broken_maker_message_does_not_stop_the_routing_run(completing, monkeypatch):
    def broken(*a):
        raise RuntimeError("boom")
    monkeypatch.setattr(monitor_notice, "concluded", broken)
    dispatcher.notify_investigation_completed("u1", INCIDENT)
    assert completing["routing"] == 1


# --- the monitor's option is saved -----------------------------------------------------------------

@pytest.mark.parametrize("option", [NOTIFY_CAUSE, NOTIFY_FOUND_AND_CAUSE])
def test_a_monitor_keeps_its_option_and_nothing_else(monkeypatch, option):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    kept = actions_routes._schedule_config({"monitor": True, "notify_maker": option, "incidents": True}, 3600)
    assert kept == {"interval_seconds": 3600, "monitor": True, "notify_maker": option}


@pytest.mark.parametrize("value", ["", "off", "yes", True, None])
def test_an_unknown_option_is_off(monkeypatch, value):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    assert actions_routes._schedule_config({"monitor": True, "notify_maker": value}, 3600) == \
        {"interval_seconds": 3600, "monitor": True}


def test_an_action_that_is_not_a_monitor_has_no_such_option(monkeypatch):
    monkeypatch.setenv("MONITORING_VERSION", "actions")
    assert actions_routes._schedule_config({"notify_maker": NOTIFY_CAUSE}, 3600) == {"interval_seconds": 3600}


def test_the_found_switch_is_an_org_switch_editors_may_set():
    from routes import user_preferences

    assert monitor_notice.FOUND_PREFERENCE in user_preferences.ORG_SCOPED_PREFERENCE_KEYS
    assert monitor_notice.FOUND_PREFERENCE in user_preferences.BOOLEAN_KEYS
    assert monitor_notice.FOUND_PREFERENCE not in user_preferences.ADMIN_ONLY_PREFERENCE_KEYS


def test_found_is_called_once_when_a_run_opens_the_incident(monkeypatch):
    """_raise tells people only when it opened the incident, not when a run is added to one."""
    from services.actions import monitor_incidents

    calls = []
    monkeypatch.setattr(monitor_notice, "found", lambda user_id, incident_id, summary: calls.append(incident_id))
    cur, conn = MagicMock(), MagicMock()

    class Ctx:
        def __enter__(self):
            return cur, conn, "org-1"

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(monitor_incidents, "_org_cursor", lambda user_id, what: Ctx())
    import chat.backend.agent.tools.trigger_rca_tool as trigger_rca_tool
    opened = []
    monkeypatch.setattr(trigger_rca_tool, "trigger_rca",
                        lambda **k: opened.append(k["source_type"]) or '{"incident_id": "%s"}' % INCIDENT)

    cur.fetchone.return_value = None  # nothing open: this run opens one
    monitor_incidents._raise("u1", {"id": "a1", "name": "Orders", "instructions": "x"}, "r1", None, "slow.", "said")
    cur.fetchone.return_value = (INCIDENT, "investigating")  # open: this run is added to it
    monitor_incidents._raise("u1", {"id": "a1", "name": "Orders", "instructions": "x"}, "r2", None, "slow.", "said")
    assert calls == [INCIDENT]
    assert opened == ["monitor"]  # the incident says a monitor opened it, not a person


def test_the_cause_text_has_one_period_after_a_title_that_ends_with_one():
    from utils.notifications.text_service import investigation_completed_text

    text = investigation_completed_text({"incident_id": INCIDENT, "severity": "medium", "service": "unknown",
                                         "alert_title": "Aurora monitor: Orders: disk is full.",
                                         "aurora_summary": "The WAL archive filled the disk."})
    assert "disk is full. The WAL" in text
    assert ".." not in text.split("http")[0]
