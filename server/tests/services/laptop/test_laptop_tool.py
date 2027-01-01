"""laptop_exec: read-only in every mode, gated like every other command, and honest when offline."""

import dataclasses
import json
from types import SimpleNamespace

import pytest

import chat.backend.agent.tools.laptop_tool as laptop_tool
from services.laptop import channel, routing
from services.laptop.store import Install

INSTALL = Install(id="laptop-1", org_id="org-1", user_id="user-1", name="work-laptop")
RAN_ON = {"id": "laptop-1", "name": "work-laptop", "owner_id": "user-1", "owner": "Ana", "shared": False}


@pytest.fixture
def wired(monkeypatch):
    """Everything around the tool answers yes; each test turns one thing off."""
    import utils.auth.command_gate as command_gate
    import utils.auth.connector_access as connector_access

    calls = {"gate": [], "dispatch": []}

    def gate(*, user_id, tool_name, command, shell=True):
        calls["gate"].append((tool_name, command))
        return SimpleNamespace(allowed=True, code="", block_reason="")

    def dispatch(install_id, argv, timeout):
        calls["dispatch"].append((install_id, argv, timeout))
        return {"exit_code": 0, "stdout": "cluster-a\n", "stderr": ""}

    monkeypatch.setattr(command_gate, "gate_command", gate)
    monkeypatch.setattr(connector_access, "may_use", lambda *args, **kwargs: True)
    monkeypatch.setattr(laptop_tool, "_org_of", lambda user_id: "org-1")
    monkeypatch.setattr(routing, "pick", lambda user_id, org_id, argv: routing.Route(install=INSTALL))
    monkeypatch.setattr(channel, "dispatch", dispatch)
    monkeypatch.setattr(laptop_tool, "_ran_on", lambda install: dict(RAN_ON))
    return calls


def _run(command, **kwargs):
    return json.loads(laptop_tool.laptop_exec(command, user_id="user-1", session_id="s", **kwargs))


def test_a_read_runs_on_the_laptop_and_its_output_comes_back(wired):
    result = _run("aws ecs list-clusters --profile work")

    assert result["success"] is True
    assert result["output"] == "cluster-a"
    assert result["provider"] == "laptop"
    assert wired["dispatch"] == [("laptop-1", ["aws", "ecs", "list-clusters", "--profile", "work"], 60)]


def test_a_write_is_refused_before_the_gate_or_any_laptop_sees_it(wired):
    result = _run("kubectl delete pod api-1")

    assert result["success"] is False
    assert result["code"] == "READ_ONLY"
    assert wired["gate"] == [] and wired["dispatch"] == []


def test_read_only_holds_in_agent_mode_too(wired, monkeypatch):
    # The mode decides for the server's own executors. It never decides for a laptop.
    import utils.cloud.cloud_utils as cloud_utils
    monkeypatch.setattr(cloud_utils, "get_mode_from_context", lambda: "agent", raising=False)

    assert _run("aws ec2 terminate-instances --instance-ids i-1")["code"] == "READ_ONLY"
    assert wired["dispatch"] == []


def test_the_whole_command_is_what_the_gate_judges(wired):
    _run("gh run list --repo acme/api --limit 5")
    assert wired["gate"] == [("laptop_exec", "gh run list --repo acme/api --limit 5")]


def test_a_gate_block_stops_the_command(wired, monkeypatch):
    import utils.auth.command_gate as command_gate
    monkeypatch.setattr(command_gate, "gate_command", lambda **kwargs: SimpleNamespace(
        allowed=False, code="POLICY_DENIED", block_reason="No matching allow rule"))

    result = _run("aws s3 ls")

    assert result["code"] == "POLICY_DENIED"
    assert wired["dispatch"] == []


def test_a_role_without_the_connector_is_refused(wired, monkeypatch):
    import utils.auth.connector_access as connector_access
    monkeypatch.setattr(connector_access, "may_use", lambda *args, **kwargs: False)
    monkeypatch.setattr(connector_access, "denial_text", lambda user_id, provider: "not granted")

    assert _run("aws s3 ls")["code"] == "CONNECTOR_DENIED"
    assert wired["dispatch"] == []


def test_no_laptop_online_is_said_plainly_and_does_not_look_like_a_ran_command(wired, monkeypatch):
    monkeypatch.setattr(routing, "pick", lambda *args: routing.Route(
        code=routing.OFFLINE, reason="no laptop is online right now"))

    result = _run("aws s3 ls")

    assert result["success"] is False and result["code"] == routing.OFFLINE
    # Detection counts a failure as "ran and failed" only when final_command is
    # present; an offline laptop must never count as the target failing.
    assert "final_command" not in result


def test_a_laptop_that_stops_answering_is_offline_not_a_crash(wired, monkeypatch):
    def gone(*args):
        raise channel.LaptopUnavailable("the laptop did not pick the command up")
    monkeypatch.setattr(channel, "dispatch", gone)

    assert _run("aws s3 ls")["code"] == routing.OFFLINE


def test_every_command_a_laptop_was_handed_says_which_laptop_and_whose_login(wired, monkeypatch):
    assert _run("aws s3 ls")["laptop"] == RAN_ON

    monkeypatch.setattr(channel, "dispatch", lambda *args: {"exit_code": 1, "stdout": "", "stderr": "AccessDenied"})
    failed = _run("aws s3 ls")
    assert failed["success"] is False and failed["laptop"] == RAN_ON

    monkeypatch.setattr(channel, "dispatch", lambda *args: {"refused": "not in scope"})
    assert _run("aws s3 ls")["laptop"] == RAN_ON

    def slow(*args):
        raise channel.LaptopTimeout("the laptop did not answer within 60 seconds")
    monkeypatch.setattr(channel, "dispatch", slow)
    assert _run("aws s3 ls")["laptop"] == RAN_ON, "it was handed over, so it may have run"


def test_the_laptop_is_named_before_the_output_so_a_cut_record_still_has_it(wired, monkeypatch):
    monkeypatch.setattr(channel, "dispatch", lambda *args: {"exit_code": 0, "stdout": "x" * 30000, "stderr": ""})
    raw = laptop_tool.laptop_exec("aws s3 ls", user_id="user-1", session_id="s")
    # An investigation keeps the first 10,240 characters of a step's result.
    assert '"owner_id": "user-1"' in raw[:10240] and '"id": "laptop-1"' in raw[:10240]


def test_a_command_that_never_reached_a_laptop_names_none(wired, monkeypatch):
    assert "laptop" not in _run("kubectl delete pod api-1")

    def gone(*args):
        raise channel.LaptopUnavailable("the laptop did not pick the command up")
    monkeypatch.setattr(channel, "dispatch", gone)
    assert "laptop" not in _run("aws s3 ls")


def test_who_ran_it_is_read_from_the_laptop_and_its_owners_name(monkeypatch):
    from services.laptop import store

    monkeypatch.setattr(store, "owner_names", lambda ids: {"user-1": "Ana"})
    shared = Install(id="laptop-1", org_id="org-1", user_id="user-1", name="", shared=True)
    assert laptop_tool._ran_on(shared) == {
        "id": "laptop-1", "name": "laptop", "owner_id": "user-1", "owner": "Ana", "shared": True,
    }


def test_a_full_laptop_says_busy_and_that_nothing_was_sent(wired, monkeypatch):
    def full(*args):
        raise channel.LaptopBusy("the laptop is already running as many commands as it takes at once")
    monkeypatch.setattr(channel, "dispatch", full)

    result = _run("aws s3 ls")

    assert result["success"] is False and result["code"] == routing.BUSY
    assert "run this command again" in result["error"]
    # Not a run that reached the target and failed there.
    assert "final_command" not in result


def test_what_the_laptop_itself_refused_is_passed_on(wired, monkeypatch):
    monkeypatch.setattr(channel, "dispatch", lambda *args: {
        "exit_code": None, "refused": "the AWS profile 'personal' is not in scope"})

    result = _run("aws s3 ls --profile personal")

    assert result["code"] == "LAPTOP_REFUSED"
    assert "not in scope" in result["error"]
    assert "final_command" not in result


def test_a_command_that_failed_on_the_target_reports_its_own_error(wired, monkeypatch):
    monkeypatch.setattr(channel, "dispatch", lambda *args: {
        "exit_code": 254, "stdout": "", "stderr": "ResourceNotFoundException: no such cluster"})

    result = _run("aws ecs describe-clusters --clusters nope")

    assert result["success"] is False
    assert result["return_code"] == 254
    assert result["final_command"] == "aws ecs describe-clusters --clusters nope"
    assert "ResourceNotFoundException" in result["error"]


def test_long_output_is_cut_and_the_agent_is_told(wired, monkeypatch):
    monkeypatch.setattr(channel, "dispatch", lambda *args: {
        "exit_code": 0, "stdout": "x" * (laptop_tool._MAX_OUTPUT_CHARS + 5), "stderr": ""})

    output = _run("kubectl logs api-1")["output"]

    assert "output cut" in output
    assert len(output) < laptop_tool._MAX_OUTPUT_CHARS + 200


def test_without_a_user_nothing_runs(wired):
    result = json.loads(laptop_tool.laptop_exec("aws s3 ls"))
    assert result["success"] is False
    assert wired["dispatch"] == []


def test_the_inventory_the_agent_sees_names_what_runs_and_what_was_only_found(monkeypatch):
    from services.laptop import store

    install = Install(id="laptop-1", org_id="org-1", user_id="user-1", name="work-laptop", inventory={
        "tools": [
            {"id": "aws", "runnable": True, "version": "2.0", "accounts": [
                {"kind": "profile", "name": "work", "account_id": "111", "in_scope": True},
                {"kind": "profile", "name": "personal", "in_scope": False},
            ]},
            {"id": "gh", "runnable": True, "scope": {"owners": ["acme"]},
             "accounts": [{"kind": "host", "name": "github.com", "in_scope": True}]},
            {"id": "pagerduty", "label": "PagerDuty CLI", "runnable": False, "accounts": []},
        ],
        "env_hints": [{"name": "DD_API_KEY", "tool": "datadog"}],
        "repo": {"remote_host": "github.com", "remote_slug": "acme/api", "hints": ["docker"]},
    })
    monkeypatch.setattr(laptop_tool, "_org_of", lambda user_id: "org-1")
    monkeypatch.setattr(store, "org_installs", lambda user_id, org_id: [install])
    monkeypatch.setattr(channel, "live_ids", lambda ids: {"laptop-1"})

    laptop = json.loads(laptop_tool.get_laptop_tools(user_id="user-1"))["laptops"][0]

    assert laptop["online"] is True
    aws = next(p for p in laptop["programs"] if p["program"] == "aws")
    assert [a["name"] for a in aws["in_scope"]] == ["work"]
    assert next(p for p in laptop["programs"] if p["program"] == "gh")["limits"] == {"owners": ["acme"]}
    assert laptop["found_but_not_run"] == ["PagerDuty CLI"]
    assert laptop["also_configured"] == ["datadog"]
    assert laptop["repository"]["remote_slug"] == "acme/api"


def test_a_run_of_aurora_s_that_a_person_is_behind_uses_their_laptops_not_the_admin_s_it_runs_as(wired, monkeypatch):
    from services.laptop import store
    from utils.auth import connector_access as ca

    picked = []
    monkeypatch.setattr(routing, "pick", lambda user_id, org_id, argv: picked.append(user_id) or routing.Route(install=INSTALL))
    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, team: [])
    monkeypatch.setattr(ca, "load_grants", lambda _uid: [])
    monkeypatch.setattr(ca, "load_team_rules", lambda _uid: (set(), []))
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda _uid, fresh=False: "org-1")
    admins = Install(id="laptop-1", org_id="org-1", user_id="user-1", name="the admin's own", inventory={"tools": []})
    monkeypatch.setattr(store, "org_installs", lambda user_id, org_id: [admins])
    monkeypatch.setattr(channel, "live_ids", set)

    with ca.pin_run_access("user-1", {"source": "auto_monitors", "trigger": "asked", "asked_by": "editor"}):
        _run("aws ecs list-clusters --profile work")
        listed = json.loads(laptop_tool.get_laptop_tools(user_id="user-1"))
    # The admin never shared it: the person the run is for may not use it, here either.
    assert picked == ["editor"]
    assert listed["laptops"] == []
    # Nor may a run nobody is behind: only the shared ones are left for it.
    with ca.pin_run_access("user-1", {"source": "auto_monitors", "trigger": "discovery"}):
        _run("aws ecs list-clusters --profile work")
        assert json.loads(laptop_tool.get_laptop_tools(user_id="user-1"))["laptops"] == []
        monkeypatch.setattr(store, "org_installs", lambda user_id, org_id: [dataclasses.replace(admins, shared=True)])
        assert len(json.loads(laptop_tool.get_laptop_tools(user_id="user-1"))["laptops"]) == 1
        monkeypatch.setattr(store, "org_installs", lambda user_id, org_id: [admins])
    # The admin's own chat keeps using it.
    _run("aws ecs list-clusters --profile work")
    assert picked == ["editor", "", "user-1"]
    assert [laptop["name"] for laptop in json.loads(laptop_tool.get_laptop_tools(user_id="user-1"))["laptops"]] == ["the admin's own"]


def test_the_laptop_tools_are_offered_by_the_laptops_of_the_person_the_run_is_for(wired, monkeypatch):
    from utils.auth import connector_access as ca

    asked = []
    monkeypatch.setattr(routing, "usable_installs", lambda user_id, org_id: asked.append(user_id) or [])
    monkeypatch.setattr("services.laptop.runner_enabled", lambda: True)
    monkeypatch.setattr(laptop_tool, "_org_of", lambda _uid: "org-1")
    monkeypatch.setattr(ca, "load_team_grants", lambda _uid, team: [])
    monkeypatch.setattr(ca, "load_grants", lambda _uid: [])
    monkeypatch.setattr(ca, "load_team_rules", lambda _uid: (set(), []))
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda _uid, fresh=False: "org-1")

    with ca.pin_run_access("user-1", {"source": "auto_monitors", "trigger": "asked", "asked_by": "editor"}):
        laptop_tool.is_laptop_connected("user-1")
    laptop_tool.is_laptop_connected("user-1")
    # The same person as the tools then list and route by: else a laptop only the asker has is never offered.
    assert asked == ["editor", "user-1"]
