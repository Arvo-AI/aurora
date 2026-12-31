"""A change asked for by text runs once, on its own YES, and never otherwise.

The row is a small in-memory stand-in that answers the statements the module
sends.
"""
import json
import sys
import time
from types import SimpleNamespace

import pytest

from chat.backend.agent.access import ModeAccessController
from utils.auth import command_gate, command_policy, waiting_yes
from utils.auth.command_policy import CommandVerdict
from utils.cloud import cloud_utils

PHONE = "+15145550100"
META = {"source": "text", "phone": PHONE, "turn": "turn-1"}
DELETE = {"provider": "gcp", "command": "kubectl rollout restart deploy/api", "account_id": "prod-42"}


class Tool:
    metadata = None

    def __init__(self, name, func):
        self.name, self.func = name, func

    def model_copy(self, update):
        return Tool(self.name, update["func"])

    def invoke(self, args):
        return self.func(**args)


class World:
    blocked = denied = judged = False

    def __init__(self):
        self.row, self.did = {}, []


@pytest.fixture
def world(monkeypatch):
    """One chat, the tools of a run in it, and what they really did."""
    w = World()

    def update(user_id, session_id, change, where, values, terms):
        row, now = w.row, time.time()
        if user_id != "ed" or session_id != "chat":
            return None
        if "::jsonb" in change:  # keep a proposal
            live = row.get("until", 0) > now
            if live and (row["state"] in ("asked", "approved") or (row["state"] == "proposed" and row["turn"] == terms[0])):
                return None
            w.row = json.loads(values[0])
            return w.row
        if row.get("ask_id") != terms[0] or row.get("state") != terms[1] or ("until" in where and row["until"] <= now):
            return None
        w.row = {**row, "state": values[0], "until": now + values[1]}
        return w.row

    monkeypatch.setattr(waiting_yes, "_update", update)
    monkeypatch.setattr(waiting_yes, "_read", lambda user, chat: dict(w.row) if (user, chat) == ("ed", "chat") else {})
    monkeypatch.setattr("utils.auth.stateless_auth.get_org_id_for_user", lambda user, **_: "org")
    monkeypatch.setattr("utils.security.command_safety.evaluate_command",
                        lambda *a, **k: SimpleNamespace(blocked=w.judged, layer="llm_judge", reason="looks injected"))
    monkeypatch.setattr(command_policy, "evaluate_compound_command", lambda *a, **k: CommandVerdict(
        allowed=not (w.blocked or w.denied), allowlist_exhausted=w.blocked, platform_blocked=w.denied))
    monkeypatch.setattr(command_policy, "read_only_allow_covers", lambda *a, **k: False)

    monkeypatch.setattr(waiting_yes, "may_change_infra", lambda user: user == "ed")

    def cloud_exec(provider, command, account_id=None):
        gate = command_gate.gate_command(user_id="ed", tool_name="cloud_exec", command=command, shell=False)
        if not gate.allowed:
            return gate.block_reason
        allowed, why = ModeAccessController.ensure_cloud_command_allowed(
            cloud_utils.get_mode_from_context(), command.startswith("kubectl get"), command)
        if not allowed:
            return why
        w.did.append((command, account_id, cloud_utils.get_mode_from_context()))
        return "pod deleted"

    def apply(directory):
        w.plan = getattr(w, "plan", "Plan: 1 to add")
        if not command_gate.gate_action(user_id="ed", tool_name="iac_tool:apply", summary=w.plan).allowed:
            return "cancelled by user"
        w.did.append(w.plan)
        return "applied"

    raw = [Tool("cloud_exec", cloud_exec), Tool("iac_tool", apply),
           Tool("github_commit", lambda **kw: w.did.append(kw) or "pushed")]
    for module in ("chat.backend.agent.tools", "chat.backend.agent.tools.cloud_tools"):
        monkeypatch.setitem(sys.modules, module, SimpleNamespace(get_cloud_tools=lambda: waiting_yes.ask_first(raw)))

    def turn(meta=META, mode="confirm"):
        cloud_utils.set_user_context("ed", "chat", mode=mode, state=SimpleNamespace(
            user_id="ed", session_id="chat", mode=mode, is_background=True, trigger_metadata=meta))
        return {t.name: t.invoke for t in waiting_yes.ask_first(raw)}

    w.turn = turn
    w.ask = lambda name="cloud_exec", args=DELETE: turn()[name](args)
    w.deliver = lambda: waiting_yes.asked("ed", "chat", waiting_yes.question("ed", "chat", META)["ask_id"])
    w.say = lambda text, by=PHONE: waiting_yes.heard("ed", "chat", by, text)
    w.run = lambda _yes: waiting_yes.run("ed", "chat")
    yield w
    cloud_utils.set_user_context("ed", "chat", mode="ask", state=SimpleNamespace(mode="ask"))


def test_a_change_runs_once_on_its_yes_with_the_same_arguments(world):
    assert "waiting_for_yes" in world.ask() and world.did == []
    text = waiting_yes.question("ed", "chat", META)["text"]
    assert "kubectl rollout restart deploy/api" in text and "account id: prod-42" in text  # the account is shown too
    world.deliver()
    yes = world.say("Yes.")
    assert "pod deleted" in world.run(yes)
    assert world.did == [("kubectl rollout restart deploy/api", "prod-42", "agent")]
    assert world.run(yes) == "" and len(world.did) == 1


def test_a_read_is_not_asked_about_and_reads_in_ask_mode(world):
    assert world.ask(args={"provider": "gcp", "command": "kubectl get pods"}) == "pod deleted"
    assert world.did[0][2] == "ask" and world.row == {}


def test_a_command_the_org_allows_is_asked_about_too_and_one_it_blocks_can_be_approved(world):
    for world.blocked in (False, True):
        world.row, world.did[:] = {}, []
        assert "waiting_for_yes" in world.ask()
        world.deliver()
        world.run(world.say("yes"))
        assert len(world.did) == 1


@pytest.mark.parametrize("flag", ["judged", "denied"])
def test_what_the_guardrails_or_the_platform_refuse_is_never_asked_about(world, flag):
    setattr(world, flag, True)
    assert "blocked" in world.ask().lower() and world.row == {}


@pytest.mark.parametrize("flag", ["judged", "denied"])
def test_a_rule_added_after_the_question_still_counts(world, flag):
    world.ask(), world.deliver()
    yes = world.say("yes")
    setattr(world, flag, True)
    world.run(yes)
    assert world.did == []


def test_no_yes_counts_before_the_question_was_delivered(world):
    world.ask()
    assert world.say("yes") is None


def test_what_they_wrote_before_they_saw_the_question_ends_it(world):
    world.ask()
    world.say("never mind, don't rename it")
    world.deliver()
    assert "before they saw the question" in world.run("x")
    world.say("yes")  # to whatever Aurora said next
    world.run("x")
    assert world.did == []


def test_a_yes_from_another_phone_is_not_theirs(world):
    world.ask(), world.deliver()
    assert world.say("yes", by="+15145550199") is None and world.row["state"] == "asked"


@pytest.mark.parametrize("words", ["yes but only staging", "wait is that prod?", "no", "ok thanks", "yes?", "yes \U0001F44E", "yes no"])
def test_anything_but_a_yes_drops_it(world, words):
    world.ask(), world.deliver()
    assert world.say(words) is None and world.say("yes") is None


@pytest.mark.parametrize("words", ["YES", "Yes, thanks!", "yes please \U0001F64F", "Yes, go ahead.", "sure", "yes \U0001F44D\U0001F3FD"])
def test_a_yes_in_a_persons_own_words_is_a_yes(world, words):
    world.ask(), world.deliver()
    assert world.say(words)


def test_wait_stops_a_yes_that_has_not_started_and_thanks_does_not(world):
    world.ask(), world.deliver()
    yes = world.say("yes")
    world.say("thanks")
    assert world.row["state"] == "approved"
    world.say("actually, hold off")
    assert "nothing was run" in world.run(yes) and world.did == [] and world.run(yes) == ""  # the model is told, once


def test_a_yes_after_ten_minutes_runs_nothing(world):
    world.ask(), world.deliver()
    world.row["until"] = time.time() - 1
    assert world.say("yes") is None
    assert "ran out" in world.run(None) and world.run(None) == ""  # said once


def test_a_yes_that_waited_too_long_for_a_worker_runs_nothing(world):
    world.ask(), world.deliver()
    yes = world.say("yes")
    world.row["until"] = time.time() - 1
    assert "nothing was run" in world.run(yes) and world.did == [] and world.run(yes) == ""


def test_a_worker_that_died_in_the_middle_never_repeats_it(world):
    world.ask(), world.deliver()
    yes = world.say("yes")
    waiting_yes._step("ed", "chat", yes, "approved", "taken")  # then the worker was killed
    assert "may have run" in world.run(yes) and world.did == []
    assert waiting_yes.unsure("ed", "chat") == ""  # said once


def test_one_change_per_question_and_a_waiting_yes_is_not_replaced(world):
    world.ask()
    assert "One at a time" in world.ask(args={**DELETE, "command": "kubectl delete pod api-8a"})
    world.deliver()
    assert "One at a time" in world.ask(args={**DELETE, "command": "kubectl delete pod api-8a"})  # a YES is for what was seen
    yes = world.say("yes")
    assert "One at a time" in world.ask(args={**DELETE, "command": "kubectl delete ns prod"})
    world.run(yes)
    assert world.did[0][0] == "kubectl rollout restart deploy/api"


def test_a_terraform_plan_that_changed_since_is_not_applied(world):
    assert "waiting_for_yes" in world.ask("iac_tool", {"directory": "net"})  # not "cancelled by user"
    world.deliver()
    yes, world.plan = world.say("yes"), "Plan: 0 to add, 9 to destroy"
    world.run(yes)
    assert world.did == []


def test_a_tool_that_always_writes_is_held_with_all_it_was_given(world):
    args = {"repo": "acme/api", "commit_message": "roll back", "branch": "main"}
    assert "waiting_for_yes" in world.ask("github_commit", args) and world.did == []
    assert "roll back" in waiting_yes.question("ed", "chat", META)["text"]
    world.deliver()
    world.run(world.say("yes"))
    assert world.did == [args]


@pytest.mark.parametrize("name, args, held", [
    ("bitbucket_pull_requests", {"action": "approve_pr"}, True), ("bitbucket_pull_requests", {"action": "get_pr"}, False),
    ("gitlab", {"action": "apply_fix"}, True), ("write_artifact", {"title": "Runbook"}, True),
    ("write_memory", {"category": "runbook"}, False), ("append_to_memory", {"category": "personal"}, False)])
def test_writes_no_list_knows_are_held_too(world, name, args, held):
    world.turn()
    call = waiting_yes._noted(lambda **kwargs: "done", name, False)
    assert (call(**args) != "done") is held


def test_a_named_tool_that_deletes_waits_for_the_name(world):
    world.turn()
    waiting_yes._noted(lambda **kwargs: "done", "mcp_delete_file", True)(path="docs/a.md")
    assert world.row["say"] == "docs/a.md"


def test_what_cannot_be_shown_whole_is_not_asked(world):
    assert "too long" in world.ask(args={**DELETE, "command": "kubectl delete pod " + "x" * 1000}) and world.row == {}


def test_outside_this_mode_nothing_changes(world):
    world.blocked = True
    decision = lambda: command_gate.gate_command(user_id="ed", tool_name="cloud_exec", command=DELETE["command"])
    for mode in ("ask", "agent"):
        world.turn(mode=mode)
        assert decision().code == "POLICY_DENIED" and world.row == {}


def test_a_viewer_changes_no_infrastructure_even_if_the_role_was_lost_after_the_yes(world, monkeypatch):
    world.ask(), world.deliver()
    yes = world.say("yes")
    monkeypatch.setattr(waiting_yes, "may_change_infra", lambda user: False)
    assert "their role" in world.run(yes) and world.did == []
    world.row = {}
    assert "their role" in world.ask() and world.row == {}
    for action, allowed in (("plan", True), ("write", False), ("validate", False), ("apply", False)):
        assert ModeAccessController.ensure_iac_action_allowed("ask", action)[0] is allowed


@pytest.mark.parametrize("command,name", [
    ("kubectl delete pod api-8a -n prod", "api-8a"), ("gcloud compute instances delete vm-1 --zone z", "vm-1"),
    ("aws rds delete-db-instance --db-instance-identifier prod", "delete"), ("kubectl scale deploy/api --replicas 3", "YES"),
    ("Terraform will apply 1 to add and 9 to destroy", "destroy"),
    ("Delete branch 'fix-1' in acme/api", "fix-1"),
    ("helm uninstall api && echo YES", "api"), ("helm un''install api # yes", "api"), ("kubectl delete yes", "delete"),
    ("kubectl scale deploy rmq-worker dropbox-sync", "YES"), ("Create MR 'Remove dead flags' targeting 'main'", "YES"),
    ("The MCP tool 'delete_page' on your 'wiki' server will run with arguments: {}", "delete_page"),
    ("kubectl delete pod api-8a 2>&1", "api-8a"), ("kubectl delete pod api-8a >/dev/null 2>&1 | tail -5", "api-8a"),
    ("kubectl delete pod api-8a > /tmp/out", "api-8a")])
def test_a_delete_waits_for_the_exact_name(command, name):
    assert (waiting_yes._type_back(command) or "YES") == name


def test_a_terraform_plan_that_destroys_says_so_and_waits_for_the_word():
    pytest.importorskip("boto3")  # the tool needs the whole server
    from chat.backend.agent.tools.iac.iac_execution_core import summarize_plan
    plan = "  # aws_s3_bucket.logs will be created\n  # aws_db_instance.prod %s\n"
    for line, word in (("will be destroyed", "destroy"), ("must be replaced", "destroy"), ("will be created", "")):
        summary = summarize_plan(plan % line)
        assert "aws_db_instance.prod" in summary and waiting_yes._type_back(summary) == word


PLAN = """
Terraform will perform the following actions:

  # aws_db_instance.old will be destroyed
  - resource "aws_db_instance" "old" {
      - name = "old" -> null
    }

  # aws_security_group.web will be updated in-place
  ~ resource "aws_security_group" "web" {
      ~ description = <<-EOT
            first line
        EOT
      + ingress     = [
          + "%s",
        ]
      + owner_id    = (known after apply)
        # (3 unchanged attributes hidden)
    }

Plan: 0 to add, 1 to change, 1 to destroy.
"""


def test_a_yes_to_terraform_is_for_the_values_too():
    pytest.importorskip("boto3")  # the tool needs the whole server
    from chat.backend.agent.tools.iac.iac_execution_core import plan_changes
    assert plan_changes(PLAN % "10.0.0.0/8").splitlines() == [
        "aws_db_instance.old will be destroyed", "aws_security_group.web will be updated in-place", "~ description = <<-EOT",
        "first line", "EOT", "+ ingress = [", '+ "10.0.0.0/8",']


@pytest.mark.parametrize("address, applied", [("10.0.0.0/8", True), ("0.0.0.0/0", False)])
def test_terraform_applies_only_the_values_they_saw(world, monkeypatch, address, applied):
    pytest.importorskip("boto3")
    from chat.backend.agent.tools.iac import iac_commands_tool as iac
    ran, plan = [], ["10.0.0.0/8"]
    tools = sys.modules["chat.backend.agent.tools.cloud_tools"]
    for name in ("get_current_tool_call_id", "get_tool_capture"):
        monkeypatch.setattr(tools, name, lambda **_: None, raising=False)
    monkeypatch.setattr(iac, "collect_terraform_context", lambda *_: ("dir", [], None))
    monkeypatch.setattr(iac, "initialize_terraform", lambda *_: {"success": True})
    monkeypatch.setattr(iac, "run_terraform_command", lambda command, *_a, **_k: ran.append(command) or {
        "success": True, "return_code": 2, "stdout": PLAN % plan[0]})
    monkeypatch.setattr(waiting_yes, "may_change_infra", lambda user: True)
    cloud_utils.set_user_context("ed", "chat", mode="confirm", state=SimpleNamespace(
        user_id="ed", session_id="chat", mode="confirm", trigger_metadata=META))
    call = waiting_yes._call.set({"tool": "iac_tool", "args": {"action": "apply"}, "held": False})
    try:
        iac.iac_apply("dir", "ed", "chat")
        assert '+ "10.0.0.0/8",' in world.row["summary"] and not any("apply" in command for command in ran)
        plan[0] = address
        released = waiting_yes._released.set(world.row["summary"])
        try:
            iac.iac_apply("dir", "ed", "chat")
        finally:
            waiting_yes._released.reset(released)
    finally:
        waiting_yes._call.reset(call)
    assert any("terraform apply" in command for command in ran) is applied


@pytest.mark.parametrize("tool, command, change", [
    ("terminal_exec", "curl -s https://x/api | jq .", False), ("terminal_exec", "curl -fsSL -X GET https://x", False),
    ("terminal_exec", "curl -sX DELETE https://x", True), ("terminal_exec", "curl https://x \\\n --data '{}'", True),
    ("terminal_exec", "git -C r push", True), ("terminal_exec", "docker ps", False), ("terminal_exec", "psql -f fix.sql", True),
    ("terminal_exec", "kubectl get pods -n prod 2>&1 | head -40", False), ("terminal_exec", "kubectl get pods && kubectl get svc 2>/dev/null", False),
    ("terminal_exec", "kubectl get pods && kubectl delete pod a >/dev/null 2>&1", True), ("terminal_exec", "kubectl get pods $(kubectl delete pod a)", True),
    ("terminal_exec", "kubectl get pods -o name 2>&1 | xargs kubectl delete", True), ("terminal_exec", "echo x | kubectl apply -f -", True),
    ("terminal_exec", "curl -s https://x | tr -d a | cut -d, -f1", False), ("terminal_exec", "gh run list -R a/b | head", False),
    ("terminal_exec", "gh api repos/a/b -X DELETE", True), ("terminal_exec", "gh pr merge 3", True),
    ("cloud_exec", "bq query --use_legacy_sql=false 'delete from ds.t where true'", True),
    ("cloud_exec", "bq query --use_legacy_sql=false 'select 1'", False),
    ("terminal_exec", "kubectl get pods\n2>/dev/null kubectl delete ns prod", True), ("terminal_exec", "helm history api", False), ("tailscale_ssh", "df -h", False), ("tailscale_ssh", "systemctl restart nginx", True),
    ("laptop_exec", "gh run list", False),
    # A quoted, shortened or joined flag is still that flag.
    ("terminal_exec", 'curl "-XPOST" https://x', True), ("terminal_exec", "curl '-d' a=b https://x", True), ("terminal_exec", "curl --dat a https://x", True),
    ("terminal_exec", "curl --post301 https://x", True), ("terminal_exec", "curl -sK f https://x", True), ("terminal_exec", 'gh api repos/a/b "-XDELETE"', True),
    ("terminal_exec", 'gh api repos/a/b "--method" DELETE', True), ("terminal_exec", 'gh api repos/a/b "-fa=b"', True),
    ("terminal_exec", 'curl -s --request GET "https://x/api?a=b"', False),
    ("terminal_exec", "curl -XGET http://es:9200/_cat", False), ("terminal_exec", "curl -XPUT http://es:9200/a", True), ("terminal_exec", "curl -G https://p/api --data-urlencode q=up", False),
    ("terminal_exec", "curl -G -X DELETE https://p/api -d a=b", True), ("terminal_exec", "curl -G https://p --next -d a=b https://q", True),
    ("terminal_exec", "curl -oG -d a=b https://p", True), ("terminal_exec", 'curl -d "a -G" https://p', True), ("terminal_exec", "curl -d -G https://p", True),
    ("terminal_exec", "curl -sG --data-urlencode 'query=up == 0' -H 'A: b' https://p/api 2>/dev/null | jq .", False),
    ("terminal_exec", "wget --meth=DELETE https://p", True), ("terminal_exec", "wget -qO- https://p", False), ("terminal_exec", "kubectl logs a | grep terraform", False), ("terminal_exec", "cat terraform/main.tf", False),
    ("terminal_exec", "gh api -iXDELETE repos/a/b", True), ("terminal_exec", "gh api repos/a/b --paginate -q .name", False), ("terminal_exec", 'gh pr list --search "is:open"', False)])
def test_what_counts_as_a_change(tool, command, change):
    assert waiting_yes.is_change("ed", tool, command, False) is change


def test_yes_does_not_approve_a_delete(world):
    delete = {**DELETE, "command": "kubectl delete pod api-8a"}
    world.ask(args=delete)
    assert 'Reply "api-8a" (not YES) within' in waiting_yes.question("ed", "chat", META)["text"]
    world.deliver()
    assert world.say("yes") is None and world.say("api-8a") is None  # dropped by the yes
    world.ask(args=delete), world.deliver()
    assert waiting_yes._plain("Maya\u2019s report") == waiting_yes._plain("maya's report")
    world.run(world.say("Api-8a."))
    assert world.did[0][0] == delete["command"]


def test_a_name_that_would_switch_texts_off_is_not_asked_for_alone(world, monkeypatch):
    cloud_utils.set_user_context("ed", "chat", mode="confirm", state=SimpleNamespace(
        user_id="ed", session_id="chat", mode="confirm", trigger_metadata=META))
    token = waiting_yes._call.set({"tool": "call_aurora", "args": {}, "held": False})
    waiting_yes.hold("DELETE /api/actions/a1", any_role=True, type_back="End")
    waiting_yes._call.reset(token)
    assert 'Reply "delete End" (not YES) within' in waiting_yes.question("ed", "chat", META)["text"]
    world.deliver()
    assert world.say("Delete end")


@pytest.mark.parametrize("name", ["No", "Wait", "Yes"])
def test_a_name_that_is_an_answer_is_not_asked_for_alone(world, name):
    world.turn()
    token = waiting_yes._call.set({"tool": "call_aurora", "args": {}, "held": False})
    waiting_yes.hold("DELETE /api/actions/a1", any_role=True, type_back=name)
    waiting_yes._call.reset(token)
    world.deliver()
    assert world.row["say"] == "delete " + name and world.say(name) is None


@pytest.mark.parametrize("words", ["actually leave it for now", "don\u2019t do it", "nah", "not yet", "non attends", "forget it"])
def test_a_yes_can_be_taken_back_before_it_starts(world, words):
    world.ask()
    world.deliver()
    assert world.say("yes")
    world.say(words)
    world.run("x")
    assert world.did == []


def test_aurora_itself_changes_on_a_yes_through_the_web_apps_route(monkeypatch):
    from chat.backend.agent.tools import aurora_tool
    sent, held = [], []
    allowed = {"status": 200}
    lists = {"/api/actions": {"actions": [{"id": "a1", "name": "Nightly\nreport"}]}}
    monkeypatch.setattr(aurora_tool, "_send", lambda user, method, path, *rest, **may_i: (
        (allowed["status"], {"does": path.split("/")[-1].capitalize(), "to_one": "a1" in path or "a2" in path}) if may_i else sent.append((method, path)) or (200, lists.get(path, {}))))
    monkeypatch.setattr(waiting_yes, "hold", lambda summary, **how: held.append((summary, how["type_back"], how["says"])) or "waits")
    assert aurora_tool.call_aurora("post", "/api/orgs/invitations", body={"email": "a@b.co"}) == "waits" and sent == []
    assert aurora_tool.call_aurora("DELETE", "/api/actions/a1") == "waits"
    aurora_tool.call_aurora("POST", "/api/actions/a1/trigger")
    aurora_tool.call_aurora("POST", "/api/actions/a1/retire")
    aurora_tool.call_aurora("POST", "/datadog/disconnect")
    assert (aurora_tool._name_of("ed", "/slack/"), aurora_tool._name_of("ed", "/api/actions/a1/runs/export")) == (
        ("slack", ""), ("Nightly report", ""))
    assert held == [("POST /api/orgs/invitations", "", "Invitations"),
                    ("DELETE /api/actions/a1", "Nightly report", "A1: Nightly report"),
                    ("POST /api/actions/a1/trigger", "", "Trigger: Nightly report"),
                    ("POST /api/actions/a1/retire", "Nightly report", "Retire: Nightly report"),
                    ("POST /datadog/disconnect", "datadog", "Disconnect: datadog")]
    lists["/api/actions"]["actions"].append({"id": "a2", "name": "Nightly\nreport"})
    aurora_tool.call_aurora("DELETE", "/api/actions/a2")
    assert held[-1][1:] == ("Nightly report", "A2: Nightly report (id a2)")
    aurora_tool.call_aurora("POST", "/api/actions/a2/trigger")
    assert held[-1][2].endswith("Nightly report (id a2)")
    assert "POST, PUT" in aurora_tool.call_aurora("HEAD", "/api/actions/a1")
    aurora_tool.call_aurora("GET", "/api/actions")
    monkeypatch.setattr(waiting_yes, "hold", lambda summary, **how: "")
    aurora_tool.call_aurora("PATCH", "/api/orgs", body={"name": "x"})
    assert sent[-2:] == [("GET", "/api/actions"), ("PATCH", "/api/orgs")]
    allowed["status"], held[:] = 403, []
    assert "403" in aurora_tool.call_aurora("DELETE", "/api/orgs/members/u1") and held == []  # nobody is asked


def test_the_text_carries_the_whole_question_and_only_then_a_yes_counts(world, monkeypatch):
    from chat.background import task
    sent = []
    monkeypatch.setattr(task, "_last_saved_assistant_text", lambda *a, **k: "That pod is stuck. " * 80)
    monkeypatch.setattr("utils.notifications.text_recipients.find_sender",
                        lambda phone: {"is_enabled": True, "user_id": "ed"})
    monkeypatch.setattr("utils.notifications.text_service.send_text", lambda to, body: sent.append(body) or world.up)
    world.ask()
    for world.up in (False, True):
        assert task._send_response_to_text("ed", "chat", META) is world.up
        assert "kubectl rollout restart deploy/api\naccount id: prod-42" in sent[-1] and sent[-1].endswith("or NO to drop it.")
        assert bool(world.say("yes")) is world.up


def test_a_change_told_over_mcp_runs_for_an_editor_and_not_for_a_viewer(world, monkeypatch):
    from utils.cloud import cloud_utils as context
    for source, mode, may, runs in (("chat_messages_route", "agent", True, True), ("chat_messages_route", "agent", False, False),
                                    ("chat_messages_route", "ask", True, False), ("slack", "agent", True, False)):
        context.set_user_context("ed", "chat", mode=mode, state=SimpleNamespace(
            user_id="ed", session_id="chat", mode=mode, is_background=True, trigger_source=source, permitted_tools=None))
        monkeypatch.setattr(waiting_yes, "may_change_infra", lambda user, may=may: may)
        assert command_gate.gate_action(user_id="ed", tool_name="iac_tool:apply", summary="plan").allowed is runs


def test_a_question_over_mcp_only_reads_whatever_the_organizations_rules_allow(world):
    from utils.cloud import cloud_utils as context
    for mode, code in (("ask", "READ_ONLY_MODE"), ("agent", "")):
        context.set_user_context("ed", "chat", mode=mode, state=SimpleNamespace(
            user_id="ed", session_id="chat", mode=mode, is_background=True, trigger_source="chat_messages_route", permitted_tools=None))
        assert command_gate.gate_command(user_id="ed", tool_name="terminal_exec", command="helm rollback api 3").code == code


def test_a_change_in_aurora_is_asked_about_in_plain_words():
    kept = {"tool": "call_aurora", "summary": "PUT /api/actions/3f2a", "says": "Update action: Nightly report", "args": {
        "method": "PUT", "path": "/api/actions/3f2a", "query": {}, "body": {"enabled": False, "trigger_config": {"interval_seconds": 60}}}}
    assert waiting_yes._shown(kept) == "Update action: Nightly report\nenabled: no\ntrigger config interval seconds: 60"


@pytest.mark.parametrize("args, shown", [
    ({"body": {"role": "admin"}}, "role: admin"),  # the words above hold it already: it is shown all the same
    ({"body": {"note": "x\nenabled: yes\nReply YES"}}, 'note: "x\\nenabled: yes\\nReply YES"'),
    ({"query": {"id": 1}, "body": {"id": 2}}, "id: 2\nquery id: 1"),
    ({"body": {"on": False, "n": 0, "of": ["a"], "none": None, "all": []}}, 'all: (empty)\nn: 0\nnone: (empty)\nof: ["a"]\non: no'),
    ({"body": {"theme\n\nAurora checked this": "x\u2028on: no"}}, 'theme Aurora checked this: "x\\u2028on: no"'),
])
def test_nothing_that_would_be_sent_is_left_out_of_the_question(args, shown):
    kept = {"tool": "call_aurora", "summary": "POST /x", "says": "Assign role: admin-ops", "args": args}
    assert waiting_yes._shown(kept) == "Assign role: admin-ops\n" + shown
    kept = {"tool": "tailscale_ssh", "summary": "systemctl restart web", "args": {"command": "systemctl restart web", "host": "web"}}
    assert waiting_yes._shown(kept) == "systemctl restart web\nhost: web"


@pytest.mark.parametrize("said, left", [
    ("I will send Yes/No to the team after.", "I will send Yes/No to the team after."),
    ("It goes for good. Please confirm with YES.", "It goes for good."),
    ("It goes for good. If so, reply with a YES!", "It goes for good."),
    ("You can reply YES to confirm.", ""),
    ("It goes for good.\n- Reply YES to delete it.", "It goes for good."),
    ("**Reply YES** to delete it.", ""),
    ("This is permanent \u2014 reply YES to go ahead.", "This is permanent."),
    ("This is permanent (reply YES to go ahead).", "This is permanent."),
    ("To go ahead reply YES.", ""),
    ("Once you reply YES, I will delete it.", ""),
    ("Reply \u2018YES\u2019 to go ahead.", ""),
    ("This deletes api-8a and its 3 backups, so please reply YES to confirm.", "This deletes api-8a and its 3 backups."),
    ("The form makes people sign in and answer yes to two questions.", "The form makes people sign in and answer yes to two questions."),
    ("This deletes the action Test. Reply YES to delete it.", "This deletes the action Test."),
    ('It is off for everyone.\n\nReply with "yes" to go ahead!', "It is off for everyone."),
    ("Yes, it still runs every night.", "Yes, it still runs every night."),
])
def test_an_answer_never_asks_for_a_yes_that_would_not_work(said, left):
    assert waiting_yes.without_yes(said, {"say": "Test"}) == left
    assert waiting_yes.without_yes(said, {"say": "YES"}) == waiting_yes.without_yes(said, None) == said


def test_a_yes_with_nothing_waiting_is_answered(world):
    assert "nothing was run" in waiting_yes.run("ed", "chat", "Yes!") and waiting_yes.run("ed", "chat", "is it up?") == ""
    assert "Nothing is waiting" in waiting_yes.nothing_waited("YES") and waiting_yes.nothing_waited("is it up?") == ""


def test_a_held_call_still_ends_on_the_chats_list_of_steps(world):
    ended = []

    def record(func, name):
        return lambda **kwargs: ended.append((name, kwargs)) or func(**kwargs)

    world.turn()
    [tool] = waiting_yes.ask_first([Tool("github_commit", lambda **kw: "pushed")], record=record)
    assert "waiting_for_yes" in tool.invoke({"repo": "acme/api"}) and ended == [("github_commit", {"repo": "acme/api"})]
