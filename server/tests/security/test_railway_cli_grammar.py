"""Which Railway CLI commands Aurora runs: a fixed set of reads, in every mode."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import types

import pytest

import chat.backend.agent.tools.cloud_exec_tool as cloud_exec_tool
from utils.auth.command_policy import get_policy_templates
from utils.security import railway_cli_grammar
from utils.security.read_only_classifier import describe_rejection, is_read_only_command

DEPLOYMENT = "7422c95b-c604-46bc-9de4-b7a43e1fd53d"

READS = [
    "railway logs --service api --environment production --lines 200 --json",
    "railway logs -s api -e production -n 100 --filter '@level:error'",
    "railway logs --build --latest -s api --lines 300",
    f"railway logs --deployment {DEPLOYMENT} -s api --since 2h --until 1h",
    "railway logs --http --status '>=500' --method POST --path /api/users -s api --lines 50 --json",
    "railway logs --network --direction egress --dropped true -s api --lines 100",
    "railway logs --dns --rcode NXDOMAIN -s api --lines 100",
    "railway logs -p 11111111-2222-3333-4444-555555555555 -e production -s api --tail 50",
    "railway logs -s api --filter=-@method:OPTIONS --http --lines 20",
    "railway metrics --service api --since 6h --json",
    "railway metrics --all --cpu --memory --json",
    "railway metrics -s api --http --method GET --path /health --raw --json",
    "railway status --json",
    "railway status --project web --environment production --json",
    "railway list --json",
    "railway deployment list --service api --limit 20 --json",
    "railway deployments list -s api -e production",
    "railway service list --json",
    "railway service status --service api --json",
]

REFUSED = [
    # Changes Railway
    ("railway up", "'up' is not a Railway command Aurora runs"),
    ("railway up --detach --service api", "'up'"),
    ("railway redeploy --yes", "'redeploy'"),
    ("railway restart --service api", "'restart'"),
    ("railway down --yes", "'down'"),
    ("railway scale --service api", "'scale'"),
    ("railway delete --project web --yes", "'delete'"),
    ("railway add --database postgres", "'add'"),
    ("railway deploy --template postgres", "'deploy'"),
    ("railway domain", "'domain'"),
    ("railway deployment up", "'deployment up' is not a Railway command Aurora runs"),
    ("railway deployment redeploy", "'deployment redeploy'"),
    ("railway service delete --service api", "'service delete'"),
    ("railway service restart", "'service restart'"),
    ("railway environment new staging", "'environment'"),
    ("railway environment delete staging", "'environment'"),
    ("railway volume delete --volume data", "'volume'"),
    ("railway cron run", "'cron'"),
    # Returns secrets
    ("railway variable list --json", "'variable' is not a Railway command Aurora runs"),
    ("railway variables --kv", "'variables'"),
    ("railway vars", "'vars'"),
    ("railway variable set KEY=value", "'variable'"),
    ("railway run env", "'run'"),
    ("railway shell", "'shell'"),
    ("railway connect postgres", "'connect'"),
    ("railway ssh", "'ssh'"),
    ("railway environment config --json", "'environment' is not a Railway command Aurora runs"),
    # Cannot name its project, so it is of no use with an account or workspace token
    ("railway environment list --json", "'environment'"),
    ("railway volume list --json", "'volume'"),
    ("railway bucket credentials", "'bucket'"),
    ("railway postgres credentials", "'postgres'"),
    # The generic API command: any GraphQL document, mutations included
    ("railway api 'mutation { projectDelete(id: \"x\") }'", "'api' is not a Railway command Aurora runs"),
    ("railway api 'query { me { email } }'", "'api'"),
    # Writes local state, or signs in as someone else
    ("railway link --project web", "'link'"),
    ("railway unlink", "'unlink'"),
    ("railway login --browserless", "'login'"),
    ("railway logout", "'logout'"),
    ("railway service api", "'service api' is not a Railway command Aurora runs"),
    ("railway environment production", "'environment'"),
    ("railway service", "'service' is not a Railway command Aurora runs"),
    ("railway upgrade", "'upgrade'"),
    ("railway setup agent -y", "'setup'"),
    ("railway mcp", "'mcp'"),
    ("railway whoami", "'whoami'"),
    # Never returns
    ("railway metrics --watch", "option '--watch'"),
    ("railway metrics -w -s api", "option '-w'"),
    ("railway dev", "'dev'"),
    # An option before the command words, or between them
    ("railway --json status", "must come first"),
    ("railway -s api logs", "must come first"),
    ("railway service --service api status", "'service --service'"),
    ("railway deployment --json list", "'deployment --json'"),
    # A value the CLI would read as an option
    ("railway logs -s --build", "starts with '-'"),
    ("railway logs --service --json", "starts with '-'"),
    ("railway logs -f -@method:OPTIONS", "starts with '-'"),
    # An option of another read, or of none
    ("railway status --service api", "option '--service' is not accepted by 'railway status'"),
    ("railway list --project web", "option '--project' is not accepted by 'railway list'"),
    ("railway deployment list --since 1h", "option '--since' is not accepted by 'railway deployment list'"),
    ("railway logs --follow", "option '--follow'"),
    ("railway logs --token abc", "option '--token'"),
    ("railway status --help", "option '--help'"),
    ("railway logs -V", "option '-V'"),
    # More than one call should ask for
    ("railway logs -s api --lines 999999999", "'--lines' must be a number from 1 to 5000"),
    ("railway logs -s api -n 0", "'-n' must be a number from 1 to 5000"),
    ("railway logs -s api --tail=all", "'--tail' must be a number"),
    ("railway deployment list --limit 1001", "'--limit' must be a number from 1 to 1000"),
    # Shape
    ("railway", "names no Railway command"),
    ("railway logs --service", "option '--service' needs a value"),
    ("railway logs --service=", "option '--service' needs a value"),
    ("railway logs --json=1", "option '--json' takes no value"),
    ("railway logs api", "'api' is not a deployment ID"),
    ("railway logs ../x", "is not a deployment ID"),
    (f"railway logs {DEPLOYMENT} {DEPLOYMENT}", "takes one deployment ID at most"),
    ("railway status web", "takes no argument here"),
    ("railway metrics api", "takes no argument here"),
    ("railway logs -sapi", "option '-sapi'"),
    ("railway logs -db", "option '-db'"),
    ("railway logs -- up", "option '--'"),
    ("RAILWAY status", "it is not a railway command"),
    ("vercel list", "it is not a railway command"),
]


@pytest.mark.parametrize("command", READS)
def test_the_reads_are_run(command):
    assert railway_cli_grammar.rejection(shlex.split(command)) == ""
    assert is_read_only_command(command)


@pytest.mark.parametrize("command,reason", REFUSED)
def test_everything_else_is_refused_with_the_reason(command, reason):
    assert reason in railway_cli_grammar.rejection(shlex.split(command))


@pytest.mark.parametrize("command,reason", [
    ("railway status --json | sh", "must be run alone"),
    ("railway logs -s api --lines 10 | grep error", "must be run alone"),
    ("railway status; railway up", "must be run alone"),
    ("railway list && railway variables --kv", "must be run alone"),
    ('railway logs -s "$(railway variables --kv)"', "a shell would expand"),
    ("railway logs -s `reboot`", "must be run alone"),
    ("railway status --json > /tmp/out", "redirects"),
    ("railway variables", "'variables' is not a Railway command Aurora runs"),
    ("railway api 'mutation { x }'", "'api' is not a Railway command Aurora runs"),
    ("railway metrics --watch", "option '--watch'"),
    # However the CLI is spelled or reached, the same list applies
    ("RAILWAY_ENV=staging railway status", "must start with plain 'railway'"),
    ("/usr/local/bin/railway variables", "must start with plain 'railway'"),
    ("Railway status", "must start with plain 'railway'"),
    ("kubectl get pods && railway up", "must be run alone"),
])
def test_ask_mode_judges_a_railway_command_by_the_same_list(command, reason):
    assert reason in describe_rejection(command)
    assert not is_read_only_command(command)


def test_every_policy_template_allows_the_reads_and_only_as_the_first_word():
    for template in get_policy_templates():
        patterns = [re.compile(rule["pattern"]) for rule in template["allow"] if "railway" in rule["pattern"]]
        assert patterns, template["id"]
        for command in READS:
            assert any(p.search(command) for p in patterns), (template["id"], command)
        # The rule is for the reads alone: it also gates commands typed in a terminal.
        for other in ("echo railway logs", "railway service delete --service api --yes", "railway deployment up",
                      "railway deployment redeploy --yes", "railway environment delete production",
                      "railway volume delete --volume data", "railway variables", "railway up"):
            assert not any(p.search(other) for p in patterns), other


def test_every_command_the_skill_shows_is_one_aurora_runs():
    from pathlib import Path

    skill = (Path(cloud_exec_tool.__file__).parents[1] / "skills/integrations/railway/SKILL.md").read_text()
    shown = re.findall(r"`(railway (?:logs|metrics|status|list|deployment|service)[^`]*)`", skill)
    assert len(shown) >= 12
    for command in shown:
        command = command.replace("<deployment id>", DEPLOYMENT).replace("<", "").replace(">", "")
        assert railway_cli_grammar.rejection(shlex.split(command)) == "", command


def _cli_options(path):
    """Option names in the installed CLI's help for *path*, with whether each takes a value."""
    text = subprocess.run(
        ["railway", *path, "--help"], capture_output=True, text=True, timeout=60,
        env={"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent", "NO_COLOR": "1", "CI": "true",
             "RAILWAY_NO_TELEMETRY": "1", "RAILWAY_NO_AUTO_UPDATE": "1"},
    ).stdout
    found = {}
    for line in text.splitlines():
        match = re.match(r"^\s+(?:(-\w), )?(--[a-z-]+)( <)?", line)
        if match:
            for name in filter(None, match.group(1, 2)):
                found[name] = bool(match.group(3))
    return found


@pytest.mark.skipif(shutil.which("railway") is None, reason="the Railway CLI is not installed here")
@pytest.mark.parametrize("path", sorted(railway_cli_grammar._READS))
def test_every_listed_option_is_one_the_installed_cli_documents(path):
    """The list is only as good as its match with the CLI: an option listed as
    taking a value that the CLI reads as a switch would let a command word hide
    behind it."""
    documented = _cli_options(path)
    assert documented, path
    aliases = {"--tail": "--lines"}  # named in the help text of --lines only
    for name, takes_value in railway_cli_grammar._READS[path].options.items():
        name = aliases.get(name, name)
        assert name in documented, name
        assert documented[name] == takes_value, name


# ---- cloud_exec: the gate holds in every mode, before a token is loaded ----


@pytest.fixture
def exec_env(monkeypatch):
    """cloud_exec with everything around the Railway path stood in for."""
    from utils.auth import command_gate

    calls = {"token": 0, "ran": []}

    class _Allowed:
        allowed = True

    def token(user_id, provider):
        calls["token"] += 1
        return calls.get("creds")

    def run(argv, **kwargs):
        calls["ran"].append((argv, kwargs.get("env")))
        cwd = kwargs.get("cwd")
        calls["cwd"] = (cwd, os.listdir(cwd) if cwd and os.path.isdir(cwd) else None)
        return type("Done", (), {"returncode": 0, "stdout": '{"services": []}', "stderr": ""})()

    registry = types.ModuleType("chat.backend.agent.tools.cloud_tools")
    registry.get_tool_capture = lambda: None
    registry.get_current_tool_call_id = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, registry.__name__, registry)
    monkeypatch.setattr(command_gate, "gate_command", lambda **kwargs: _Allowed())
    monkeypatch.setattr(cloud_exec_tool, "connector_call_denied", lambda *args: None)
    monkeypatch.setattr(cloud_exec_tool, "get_user_token_data", token)
    monkeypatch.setattr(cloud_exec_tool, "check_cli_availability", lambda cli: True)
    monkeypatch.setattr(cloud_exec_tool, "_credential_setup_error", lambda fallback: fallback)
    monkeypatch.setattr(cloud_exec_tool, "terminal_run", run)
    monkeypatch.setattr(cloud_exec_tool, "get_mode_from_context", lambda: calls.get("mode", "agent"))
    return calls


def _exec(command):
    return json.loads(cloud_exec_tool.cloud_exec(
        "railway", command, user_id="user-1", session_id="session-1", provider_preference="railway",
    ))


@pytest.mark.parametrize("mode", ["agent", "ask"])
@pytest.mark.parametrize("command", [
    "railway variables --kv",
    "variables --kv",
    "railway api 'mutation { projectDelete(id: \"x\") }'",
    "railway up --detach",
    "redeploy --yes",
    "railway run env",
    "railway link --project web",
    "railway metrics --watch",
    "--json status",
])
def test_a_command_that_is_not_a_read_is_refused_in_every_mode(exec_env, mode, command):
    exec_env.update(mode=mode, creds={"api_token": "token-1"})

    result = _exec(command)

    assert result["success"] is False
    assert result["code"] == "READ_ONLY_CONNECTOR"
    assert exec_env["ran"] == []
    assert exec_env["token"] == 0  # refused before the token is read


@pytest.mark.parametrize("kind,variable,other", [
    ("project", "RAILWAY_TOKEN", "RAILWAY_API_TOKEN"),
    ("account", "RAILWAY_API_TOKEN", "RAILWAY_TOKEN"),
])
def test_a_read_runs_with_the_token_in_the_variable_for_its_kind(exec_env, kind, variable, other):
    exec_env["creds"] = {"api_token": "token-1", "token_kind": kind, "webhook_secret": "whsec"}

    result = _exec("logs -p prj-1 -e production --service api --lines 100 --json")

    assert result.get("success") is True, result
    (argv, env), = exec_env["ran"]
    assert argv == ["railway", "logs", "-p", "prj-1", "-e", "production", "--service", "api", "--lines", "100", "--json"]
    assert env[variable] == "token-1"
    assert other not in env
    assert set(env) == {
        "PATH", "HOME", "USER", variable, "RAILWAY_NO_TELEMETRY", "DO_NOT_TRACK", "RAILWAY_NO_AUTO_UPDATE",
        "RAILWAY_AGENT_ADVISORY", "CI", "NO_COLOR", "XDG_DATA_HOME", "XDG_CACHE_HOME",
    }
    assert "whsec" not in json.dumps(env)


def test_the_server_s_own_railway_settings_do_not_reach_the_cli(exec_env, monkeypatch):
    # RAILWAY_ENV points the CLI, and the token, at another host.
    monkeypatch.setenv("RAILWAY_ENV", "staging")
    monkeypatch.setenv("RAILWAY_PROJECT_ID", "other")
    exec_env["creds"] = {"api_token": "token-1", "token_kind": "project"}

    _exec("railway status --json")

    env = exec_env["ran"][0][1]
    assert "RAILWAY_ENV" not in env
    assert "RAILWAY_PROJECT_ID" not in env


def test_each_read_gets_a_home_and_directory_nothing_else_wrote_to(exec_env, monkeypatch):
    # The CLI keeps a login and linked projects under HOME, and reads a
    # project file from the working directory.
    monkeypatch.setattr(cloud_exec_tool, "_POD_ISOLATION", False)
    exec_env["creds"] = {"api_token": "token-1", "token_kind": "project"}

    _exec("railway status")
    first, (_, env) = exec_env["cwd"], exec_env["ran"][-1]
    _exec("railway status")
    second = exec_env["cwd"]

    assert first[1] == []  # existed, and was empty, when the command ran
    assert second[1] == []
    assert first[0] != second[0]
    assert env["HOME"] == first[0]
    assert not os.path.exists(first[0])
    assert not os.path.exists(second[0])


def test_in_a_terminal_pod_the_home_is_new_and_the_directory_is_not_writable(exec_env, monkeypatch):
    monkeypatch.setattr(cloud_exec_tool, "_POD_ISOLATION", True)
    exec_env["creds"] = {"api_token": "token-1", "token_kind": "project"}

    _exec("railway status")
    first = exec_env["ran"][-1][1]["HOME"]
    _exec("railway status")

    assert exec_env["cwd"][0] == "/"
    assert first.startswith(cloud_exec_tool._ISOLATED_HOME + "/.aurora-railway-")
    assert first != exec_env["ran"][-1][1]["HOME"]
    assert not os.path.exists(first)  # made by the CLI inside the pod, if at all


@pytest.mark.parametrize("command", [
    "railway logs --service api --lines 100",
    "railway status --json",
    "railway metrics --all --json",
    "railway logs -s api -e production --lines 10",  # an environment alone names no project
])
def test_a_token_for_many_projects_needs_the_project_named(exec_env, command):
    exec_env["creds"] = {"api_token": "token-1", "token_kind": "account"}

    result = _exec(command)

    assert exec_env["ran"] == []
    assert result["code"] == "RAILWAY_PROJECT_REQUIRED"
    assert "--project <project id> --environment <environment name>" in result["error"]


@pytest.mark.parametrize("kind,command", [
    ("account", "railway list --json"),  # reads no project
    ("account", "railway status --project=prj-1 --environment production"),
    ("project", "railway logs --service api --lines 100"),  # the token is its project
])
def test_a_command_that_needs_no_project_named_runs(exec_env, kind, command):
    exec_env["creds"] = {"api_token": "token-1", "token_kind": kind}

    assert _exec(command).get("success") is True
    assert len(exec_env["ran"]) == 1


def test_without_a_token_the_agent_is_told_to_say_so_and_carry_on(exec_env):
    exec_env["creds"] = {"webhook_secret": "whsec"}  # alerts are set up, no token

    result = _exec("railway logs --service api --lines 100")

    assert exec_env["ran"] == []
    assert "No Railway access token is saved" in result["error"]
    assert "carry on" in result["error"]


def test_the_page_offers_the_same_allow_rule_as_the_templates():
    """The Railway page adds this rule for an organization whose allow list
    predates it; it has to be the rule the templates carry."""
    from pathlib import Path

    from utils.auth.command_policy import _RAILWAY_READS, _VERCEL_READS

    page = (Path(__file__).resolve().parents[3] / "client/src/lib/webhook-alert-sources.ts").read_text()
    for rule in (_RAILWAY_READS, _VERCEL_READS):
        assert "String.raw`%s`" % rule["pattern"] in page
        assert "description: '%s'" % rule["description"] in page
        assert "priority: %d" % rule["priority"] in page
