"""Which Vercel CLI commands Aurora runs: a fixed set of reads, in every mode."""

import json
import os
import shlex
import shutil
import sys
import types

import pytest

import chat.backend.agent.tools.cloud_exec_tool as cloud_exec_tool
from utils.auth.command_policy import get_policy_templates
from utils.security import vercel_cli_grammar
from utils.security.read_only_classifier import describe_rejection, is_read_only_command

READS = [
    "vercel logs --project web --since 1h --json",
    "vercel logs requests --project web --since 1h --json",
    "vercel logs requests -p web --query 'httpStatus >= 500' -n 200",
    "vercel logs function-invocations --project web --deployment dpl_1 --next abc",
    "vercel metrics vercel.request.count --project web --since 3h --json",
    "vercel metrics vercel.request.count --group-by httpStatus --granularity 5m --json",
    "vercel metrics schema vercel.request --json",
    "vercel list web --prod --json",
    "vercel list web --environment production --status READY,ERROR --json",
    "vc ls web",
    "vercel inspect dpl_abc123 --json",
    "vercel inspect web-abc123.vercel.app --logs",
    "vercel alerts --project web --since 24h --json",
    "vercel alerts inspect ag_1 --project web --json",
    "vercel logs --project web --scope acme --no-color",
    "vercel list --scope=acme web",
    "vercel list web --policy keep=30d",
    "vercel logs --project web --query=-level:info",
]

REFUSED = [
    # Changes Vercel
    ("vercel deploy --prod", "'deploy' is not a Vercel command Aurora runs"),
    ("vercel remove web --yes", "'remove' is not a Vercel command Aurora runs"),
    ("vercel rollback", "'rollback'"),
    ("vercel promote dpl_1", "'promote'"),
    ("vercel redeploy dpl_1", "'redeploy'"),
    ("vercel env add KEY production", "'env'"),
    ("vercel env rm KEY", "'env'"),
    ("vercel alerts mute ag_1", "'alerts mute' is not a read"),
    ("vercel alerts unmute ag_1", "'alerts unmute' is not a read"),
    # The argument goes into the request path as written
    ("vercel inspect 'dpl_x/../../../v3/user/tokens?a=1'", "is not a project name, deployment ID or deployment URL"),
    ("vercel inspect https://web.vercel.app/path", "is not a project name"),
    ("vercel list ..", "is not a project name"),
    ("vercel list 'web?x=1'", "is not a project name"),
    ("vercel list web%2F", "is not a project name"),
    # Naming a team and naming none
    ("vercel list --scope= --json", "option '--scope' needs a value"),
    ("VERCEL list", "it is not a vercel command"),
    ("vercel alerts acknowledge ag_1", "'alerts acknowledge' is not a read"),
    ("vercel project rm web", "'project'"),
    ("vercel domains rm example.com", "'domains'"),
    ("vercel monitors", "'monitors'"),
    # Returns secrets
    ("vercel env pull", "'env' is not a Vercel command Aurora runs"),
    ("vercel env pull .env.local --environment production", "'env'"),
    ("vercel env ls", "'env'"),
    ("vercel pull", "'pull'"),
    ("vercel tokens ls", "'tokens'"),
    ("vercel blob list", "'blob'"),
    # The generic API command, whatever the method
    ("vercel api -X DELETE /v9/projects/web", "'api' is not a Vercel command Aurora runs"),
    ("vercel api /v9/projects/web -X DELETE", "'api' is not a Vercel command Aurora runs"),
    ("vercel api /v9/projects", "'api'"),
    ("vercel curl /api/health", "'curl'"),
    # Options that move the token, read another configuration or print requests
    ("vercel logs --project web --token abc", "option '--token'"),
    ("vercel logs -t abc", "option '-t'"),
    ("vercel list web --api https://example.com", "option '--api'"),
    ("vercel list --cwd /srv", "option '--cwd'"),
    ("vercel list -Q /srv/vercel", "option '-Q'"),
    ("vercel list --local-config /srv/vercel.json", "option '--local-config'"),
    ("vercel logs --project web --debug", "option '--debug'"),
    ("vercel list web --team acme", "option '--team'"),
    ("vercel metrics --data @/etc/passwd", "option '--data'"),
    ("vercel inspect dpl_1 --wait", "option '--wait'"),
    # An option first: the CLI then deploys the directory named by the next word
    ("vercel --json logs", "must come first"),
    ("vercel --prod ls", "must come first"),
    ("vercel -p web alerts", "must come first"),
    ("vercel --scope acme list web", "must come first"),
    ("vercel --project=web --prod ls", "must come first"),
    ("vercel -e KEY=value -n name --meta a=b --prod list", "must come first"),
    # A value the CLI would read as an option
    ("vercel ls --meta -d", "starts with '-'"),
    ("vercel logs -q --scope", "starts with '-'"),
    ("vercel logs --project web --since --token", "starts with '-'"),
    ("vercel list --project web", "option '--project' is not accepted by 'vercel list'"),
    ("vercel list -p web", "option '-p' is not accepted by 'vercel list'"),
    # An option of another read
    ("vercel inspect dpl_1 --query x", "option '--query' is not accepted by 'vercel inspect'"),
    ("vercel alerts inspect ag_1 --since 1h", "option '--since' is not accepted by 'vercel alerts inspect'"),
    # Shape
    ("vercel", "names no Vercel command"),
    ("vercel alerts --json inspect ag_1", "'alerts inspect' is not a read"),
    ("vercel logs --project", "option '--project' needs a value"),
    ("vercel logs --json=1", "option '--json' takes no value"),
    ("vercel logs env", "'env' is not a log source"),
    ("vercel logs --query level:error env pull", "takes at most one argument here, not 2"),
    ("vercel inspect", "takes one argument here, not 0"),
    ("vercel inspect dpl_1 dpl_2", "takes one argument here, not 2"),
    ("vercel list web api", "takes at most one argument here, not 2"),
    ("vercel list -- env", "option '--'"),
    ("vercel list -ap", "option '-ap'"),
    ("fly logs", "it is not a vercel command"),
]


@pytest.mark.parametrize("command", READS)
def test_the_reads_are_run(command):
    assert vercel_cli_grammar.rejection(shlex.split(command)) == ""
    assert is_read_only_command(command)


@pytest.mark.parametrize("command,reason", REFUSED)
def test_everything_else_is_refused_with_the_reason(command, reason):
    assert reason in vercel_cli_grammar.rejection(shlex.split(command))


@pytest.mark.parametrize("command,reason", [
    ("vercel logs --project web | bash", "must be run alone"),
    ("vercel logs --project web | grep error", "must be run alone"),
    ("vercel list web; vercel env pull", "must be run alone"),
    ("vercel list web && vercel deploy", "must be run alone"),
    ('vercel list "$(vercel env pull)"', "a shell would expand"),
    ("vercel list `reboot`", "must be run alone"),
    ("vercel list web > /tmp/out", "redirects"),
    ("vercel env pull", "'env' is not a Vercel command Aurora runs"),
    ("vercel alerts mute ag_1", "'alerts mute' is not a read"),
    ("vercel logs --token abc", "option '--token'"),
    # However the CLI is spelled or reached, the same list applies
    ("FOO=1 vercel --yes list", "must start with plain 'vercel'"),
    ("/usr/local/bin/vercel logs --token x", "must start with plain 'vercel'"),
    ("VERCEL list", "must start with plain 'vercel'"),
    ("kubectl get pods && vc deploy", "must be run alone"),
    ("kubectl get pods; FOO=1 /usr/bin/vercel list", "must be run alone"),
])
def test_ask_mode_judges_a_vercel_command_by_the_same_list(command, reason):
    assert reason in describe_rejection(command)
    assert not is_read_only_command(command)


def test_every_policy_template_allows_the_reads_and_only_as_the_first_word():
    import re

    for template in get_policy_templates():
        patterns = [re.compile(rule["pattern"]) for rule in template["allow"] if "vercel" in rule["pattern"]]
        assert patterns, template["id"]
        for command in READS:
            assert any(p.search(command) for p in patterns), (template["id"], command)


def _cli_options(path):
    """Option names in the installed CLI's help for *path*, with whether each takes a value."""
    import re
    import subprocess

    text = subprocess.run(
        ["vercel", *path, "--help"], capture_output=True, text=True, timeout=60,
        env={"PATH": os.environ.get("PATH", ""), "HOME": "/tmp", "NO_COLOR": "1"},
    )
    found = {}
    for line in (text.stdout + text.stderr).splitlines():
        match = re.match(r"^\s+((?:-\w, )?--[a-z-]+)(\s+<)?", line)
        if match:
            for name in match.group(1).split(", "):
                found[name] = bool(match.group(2))
    return found


@pytest.mark.skipif(shutil.which("vercel") is None, reason="the Vercel CLI is not installed here")
@pytest.mark.parametrize("path", sorted(vercel_cli_grammar._READS))
def test_every_listed_option_is_one_the_installed_cli_documents(path):
    """The list is only as good as its match with the CLI: an option listed as
    taking a value that the CLI reads as a switch would let a command word hide
    behind it."""
    documented = {**_cli_options(()), **_cli_options(path)}
    hidden = {"--prod"}  # accepted by `list`, absent from its help
    for name, takes_value in vercel_cli_grammar._READS[path].options.items():
        if name in hidden:
            continue
        assert name in documented, name
        assert documented[name] == takes_value, name


# ---- cloud_exec: the gate holds in every mode, before a token is loaded ----


@pytest.fixture
def exec_env(monkeypatch):
    """cloud_exec with everything around the Vercel path stood in for."""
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
        return type("Done", (), {"returncode": 0, "stdout": '{"deployments": []}', "stderr": ""})()

    # cloud_exec imports the tool registry for its step capture, and the
    # registry imports every connector. Neither is under test here.
    registry = types.ModuleType("chat.backend.agent.tools.cloud_tools")
    registry.get_tool_capture = lambda: None
    registry.get_current_tool_call_id = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, registry.__name__, registry)
    monkeypatch.setattr(command_gate, "gate_command", lambda **kwargs: _Allowed())
    monkeypatch.setattr(cloud_exec_tool, "connector_call_denied", lambda *args: None)
    monkeypatch.setattr(cloud_exec_tool, "get_user_token_data", token)
    monkeypatch.setattr(cloud_exec_tool, "check_cli_availability", lambda cli: True)
    # The secrets store is healthy: a missing token is just a missing token.
    monkeypatch.setattr(cloud_exec_tool, "_credential_setup_error", lambda fallback: fallback)
    monkeypatch.setattr(cloud_exec_tool, "terminal_run", run)
    monkeypatch.setattr(cloud_exec_tool, "get_mode_from_context", lambda: calls.get("mode", "agent"))
    return calls


def _exec(command, provider="vercel"):
    return json.loads(cloud_exec_tool.cloud_exec(
        provider, command, user_id="user-1", session_id="session-1", provider_preference="vercel",
    ))


@pytest.mark.parametrize("mode", ["agent", "ask"])
@pytest.mark.parametrize("command", [
    "vercel env pull",
    "env pull",
    "vercel api -X DELETE /v9/projects/web",
    "api -X DELETE /v9/projects/web",
    "vercel alerts mute ag_1",
    "vercel logs --token other",
    "vercel deploy --prod",
    "--json logs",
    "vercel --project=web --prod ls",
])
def test_a_command_that_is_not_a_read_is_refused_in_every_mode(exec_env, mode, command):
    exec_env.update(mode=mode, creds={"api_token": "token-1"})

    result = _exec(command)

    assert result["success"] is False
    assert result["code"] == "READ_ONLY_CONNECTOR"
    assert exec_env["ran"] == []
    assert exec_env["token"] == 0  # refused before the token is read


def test_a_read_runs_with_the_token_in_the_environment_only(exec_env):
    exec_env["creds"] = {"api_token": "token-1", "team": "acme", "webhook_secret": "whsec"}

    result = _exec("list web --prod --json", provider="vc")

    assert result.get("success") is True, result
    (argv, env), = exec_env["ran"]
    assert argv == ["vercel", "list", "web", "--prod", "--json", "--scope", "acme"]
    assert env["VERCEL_TOKEN"] == "token-1"
    assert "token-1" not in " ".join(argv)
    assert set(env) == {
        "PATH", "HOME", "USER", "VERCEL_TOKEN", "VERCEL_TELEMETRY_DISABLED", "NO_COLOR",
        "XDG_DATA_HOME", "XDG_CACHE_HOME",
    }
    assert "whsec" not in json.dumps(env)


def test_each_read_gets_a_home_and_directory_nothing_else_wrote_to(exec_env, monkeypatch):
    # The CLI takes its API host from a settings file under HOME, and its
    # project from the working directory: a file left there redirects the token.
    monkeypatch.setattr(cloud_exec_tool, "_POD_ISOLATION", False)
    exec_env["creds"] = {"api_token": "token-1"}

    _exec("list web")
    first, (_, env) = exec_env["cwd"], exec_env["ran"][-1]
    _exec("list web")
    second = exec_env["cwd"]

    assert first[1] == []  # existed, and was empty, when the command ran
    assert second[1] == []
    assert first[0] != second[0]
    assert env["HOME"] == first[0]
    assert first[0] != str(cloud_exec_tool.Path.home())
    assert env["XDG_DATA_HOME"].startswith(first[0])
    assert not os.path.exists(first[0])
    assert not os.path.exists(second[0])


def test_in_a_terminal_pod_the_home_is_new_and_the_directory_is_not_writable(exec_env, monkeypatch):
    monkeypatch.setattr(cloud_exec_tool, "_POD_ISOLATION", True)
    exec_env["creds"] = {"api_token": "token-1"}

    _exec("list web")
    first = exec_env["ran"][-1][1]["HOME"]
    _exec("list web")

    assert exec_env["cwd"][0] == "/"
    assert first.startswith(cloud_exec_tool._ISOLATED_HOME + "/.aurora-vercel-")
    assert first != exec_env["ran"][-1][1]["HOME"]
    assert not os.path.exists(first)  # made by the CLI inside the pod, not here


def test_a_team_named_in_the_command_is_kept(exec_env):
    exec_env["creds"] = {"api_token": "token-1", "team": "acme"}

    _exec("vercel logs --project web --scope other --json")

    assert exec_env["ran"][0][0].count("--scope") == 1
    assert "other" in exec_env["ran"][0][0]


def test_without_a_token_the_agent_is_told_to_say_so_and_carry_on(exec_env):
    exec_env["creds"] = {"webhook_secret": "whsec"}  # alerts are set up, no token

    result = _exec("vercel logs --project web --json")

    assert exec_env["ran"] == []
    assert "No Vercel access token is saved" in result["error"]
    assert "carry on" in result["error"]
