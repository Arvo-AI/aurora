"""What the opening of a case tells the people who receive it.

When Aurora opens a case on its own, the first question is what made it look.
The title is the one field the Slack routing prompt always carries, so the
trigger has to be readable from it alone.
"""

import json
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.detection.cases import case_description, case_title, origin_sentence

_CHECK = {
    "name": "checkout crashloops",
    "revision": 2,
    "asset": "checkout",
    "prediction": "checkout pods enter CrashLoopBackOff",
    "command": "kubectl get pods -n checkout --no-headers | grep -c CrashLoopBackOff",
    "assertion": {"expect": "number", "op": "eq", "value": 0},
    "origin": {"kind": "incident", "ref": "INC 12"},
}


def test_the_title_alone_says_a_check_fired_and_on_what():
    title = case_title(_CHECK)
    assert "checkout crashloops" in title
    assert "checkout" in title
    assert "check" in title.lower()


def test_a_long_name_cannot_push_the_asset_out_of_the_title():
    title = case_title(dict(_CHECK, name="x" * 255, asset="checkout"))
    assert len(title) <= 200
    assert title.endswith("failing on checkout")
    assert len(case_title(dict(_CHECK, name="x" * 255, asset="y" * 512))) <= 200


def test_the_description_carries_what_was_seen_and_why_the_check_exists():
    description = case_description(_CHECK, "3")
    assert "Value seen: 3" in description
    assert "INC 12" in description
    assert _CHECK["command"] in description


def test_an_unrecorded_origin_is_stated_rather_than_invented():
    assert "not recorded" in origin_sentence({})
    assert "not recorded" in origin_sentence({"kind": "mystery"})


def test_an_incident_is_refused_rather_than_created_in_another_org(monkeypatch):
    # A check's owner moved orgs. Opening the case as them would put the old
    # org's command and output into the new org's incident.
    from chat.backend.agent.tools import trigger_rca_tool

    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda _uid: "org-b")
    result = json.loads(trigger_rca_tool.trigger_rca(
        issue_description="check failed", user_id="user-1", expected_org_id="org-a",
    ))
    assert "error" in result
    assert "incident_id" not in result


def test_a_windowed_check_is_handed_over_with_the_span_that_failed():
    # The stored command has placeholders. An investigation cannot run that.
    from datetime import datetime, timezone

    windowed = dict(
        _CHECK, window_seconds=600, lag_seconds=120,
        command="logging read 'timestamp>={from} AND timestamp<={to}' | jq length",
    )
    fired_at = datetime(2026, 11, 10, 14, 15, tzinfo=timezone.utc)
    description = case_description(windowed, "81", fired_at)
    assert "timestamp>=2026-11-10T14:03:00Z AND timestamp<=2026-11-10T14:13:00Z" in description
    assert "{from}" not in description


@pytest.mark.parametrize("by_hand", [True, False])
def test_a_case_opened_on_a_later_try_still_says_who_ran_the_check(monkeypatch, by_hand):
    # The schedule retries a case that did not open. What it knows is on the fire.
    from services.detection import runner

    cur = MagicMock()
    cur.fetchone.return_value = (None, by_hand)

    @contextmanager
    def org_cursor(*_a):
        yield cur, MagicMock()

    opened = MagicMock(return_value="i1")
    monkeypatch.setattr(runner, "_org_cursor", org_cursor)
    monkeypatch.setattr(runner, "_org_of", lambda *_a: "o1")
    monkeypatch.setattr(runner, "get_check_for_case", lambda *_a: dict(_CHECK, state=runner.STATE_PROVEN))
    monkeypatch.setattr(runner, "reserve_case", lambda *_a: True)
    monkeypatch.setattr(runner, "link_fire_to_case", MagicMock())
    monkeypatch.setattr(runner.cases, "find_open_case", lambda *_a: None)
    monkeypatch.setattr(runner.cases, "open_case", opened)

    runner._open_or_join_case("f1", "c1", "o1", "u1", "3")
    assert opened.call_args.kwargs["by_aurora"] is not by_hand


def test_an_incident_confirmed_from_a_chat_report_is_auroras(monkeypatch):
    from chat.backend.agent.tools import trigger_rca_tool
    from services.detection import chat_intake
    from utils.auth import connector_access

    seen = []
    rca = MagicMock(side_effect=lambda **_k: seen.append(connector_access.pinned_roles()) or '{"incident_id": "i1"}')
    monkeypatch.setattr(trigger_rca_tool, "trigger_rca", rca)
    monkeypatch.setattr(connector_access, "load_grants", lambda _uid: [])
    assert chat_intake.open_incident({"id": "r1", "claim": "checkout is slow"}, "u1", "o1", "", "", "", "") == "i1"
    assert rca.call_args.kwargs["by_aurora"] is True
    # A retry opens it outside the look, where nothing else limits it.
    assert seen == [["viewer"]]
    assert connector_access.pinned_roles() is None


@pytest.mark.parametrize("run, internal, by_aurora", [
    ({"source": "action", "trigger": "schedule"}, False, True),
    ({"source": "action"}, False, False),                          # Run now
    ({"source": "slack"}, False, False),
    ({"source": "action", "trigger": "schedule"}, True, False),    # says so itself
])
def test_an_incident_the_agent_opens_belongs_to_who_started_its_run(monkeypatch, run, internal, by_aurora):
    from chat.backend.agent.tools import trigger_rca_tool

    pool = MagicMock()
    cur = pool.get_admin_connection.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = None  # stop once the incident is written
    state = SimpleNamespace(is_background=True, incident_id=None, trigger_metadata=run)
    # Whole modules: other tests leave stand-ins for some of them.
    for name, contents in {
        "utils.db.connection_pool": {"db_pool": pool},
        "utils.auth.stateless_auth": {"get_org_id_for_user": lambda _uid: "o1", "set_rls_context": MagicMock()},
        "chat.background.task": {"is_background_chat_allowed": lambda _uid: True},
        "chat.backend.agent.tools.cloud_tools": {"get_state_context": lambda: state},
    }.items():
        monkeypatch.setitem(sys.modules, name, SimpleNamespace(**contents))

    trigger_rca_tool.trigger_rca("checkout is slow", user_id="u1", dedupe_key="k" if internal else None)
    assert json.loads(cur.execute.call_args.args[1][-1])["by_aurora"] is by_aurora
    assert "access_as" not in _incident_metadata(cur)

    # A guest's limit is kept on the incident, where a continuation reads it.
    from utils.auth import connector_access
    monkeypatch.setattr(connector_access, "load_grants", lambda _uid: [])
    with connector_access.pin_sender_access("u1", "general_viewer"):
        trigger_rca_tool.trigger_rca("checkout is slow", user_id="u1", dedupe_key="k" if internal else None)
    assert _incident_metadata(cur)["access_as"] == "general_viewer"

    # And so is Aurora's, for the problem a monitor it made found.
    monkeypatch.setattr(connector_access, "load_team_grants", lambda _uid, _team: [])
    monkeypatch.setattr(connector_access, "load_team_rules", lambda _uid: (set(), []))
    marks = {"access_as": "aurora", "nobody": True}
    with connector_access.pin_run_access("u1", {"source": "chat", **marks}):
        trigger_rca_tool.trigger_rca("checkout is slow", user_id="u1", dedupe_key="k" if internal else None)
    assert marks.items() <= _incident_metadata(cur).items()


def _incident_metadata(cur):
    insert = [c.args[1] for c in cur.execute.call_args_list if "INSERT INTO incidents" in c.args[0]][-1]
    return json.loads(insert[-1])
