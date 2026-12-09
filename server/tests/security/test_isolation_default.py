from unittest.mock import Mock
import pytest


@pytest.mark.parametrize(("text","expected"), [(None,True), ("TrUe",True), ("",False), ("0",False), ("disabled",False), (" FALSE ",False)])
def test_isolation_is_on_when_unset_or_true(monkeypatch, text, expected):
    from utils.terminal.isolation import pod_isolation_enabled
    if text is None:
        monkeypatch.delenv("ENABLE_POD_ISOLATION", raising=False)
    else:
        monkeypatch.setenv("ENABLE_POD_ISOLATION", text)
    assert pod_isolation_enabled() is expected


def test_local_ssh_uses_configless_argv_and_an_explicit_environment(monkeypatch):
    from chat.backend.agent.tools import tailscale_ssh_tool as ssh
    import subprocess
    import json
    monkeypatch.setenv("AURORA_FIXTURE_PRIVATE", "fixture")
    monkeypatch.setenv("ENABLE_POD_ISOLATION", "false")
    run = Mock(return_value=Mock(returncode=0, stdout="ok", stderr=""))
    monkeypatch.setattr(subprocess, "run", run)
    assert json.loads(ssh._execute_ssh_local("fixture.example", "status", "member", 10, "fixture"))["success"]
    args, kwargs = run.call_args
    assert args[0][:3] == ["ssh", "-F", "/dev/null"]
    assert "--" in args[0] and args[0][-2:] == ["member@fixture.example", "status"]
    assert "env" in kwargs and "AURORA_FIXTURE_PRIVATE" not in kwargs["env"]


def test_the_chart_turns_isolation_on_and_compose_keeps_it_off():
    """Kubernetes installs get terminal pods by default. Compose has no cluster to start them in."""
    from pathlib import Path
    import re
    import yaml
    root = Path(__file__).resolve().parents[3]
    assert yaml.safe_load((root / "deploy/helm/aurora/values.yaml").read_text())["config"]["ENABLE_POD_ISOLATION"] == "true"
    for name in ("docker-compose.yaml", "docker-compose.prod-local.yml", "docker-compose.airtight.yml"):
        found = re.findall(r"ENABLE_POD_ISOLATION: (.+)", (root / name).read_text())
        assert found and set(found) == {"${ENABLE_POD_ISOLATION:-false}"}, name
    assert re.search(r"^ENABLE_POD_ISOLATION=false$", (root / ".env.example").read_text(), re.M)


def test_a_user_name_with_punctuation_connects_as_root_as_before(monkeypatch):
    from chat.backend.agent.tools import tailscale_ssh_tool as ssh
    import json
    seen = {}
    monkeypatch.setattr(ssh, "_valid_destination", lambda host, user: seen.update(user=user) or False)
    assert not json.loads(ssh.tailscale_ssh("fixture.example", "status", "ec2-user", user_id="u", session_id="s"))["success"]
    assert seen["user"] == "root"
    ssh.tailscale_ssh("fixture.example", "status", "member", user_id="u", session_id="s")
    assert seen["user"] == "member"


def test_with_isolation_on_ssh_never_runs_from_this_container(monkeypatch):
    """A terminal pod setting that is missing refuses the command, as it does for every other terminal command."""
    from chat.backend.agent.tools import tailscale_ssh_tool as ssh
    from utils.terminal import terminal_pod_manager
    import json
    import subprocess
    monkeypatch.setenv("ENABLE_POD_ISOLATION", "true")
    run = Mock(return_value=Mock(returncode=0, stdout="ok", stderr=""))
    monkeypatch.setattr(subprocess, "run", run)
    assert not json.loads(ssh._execute_ssh_local("fixture.example", "status", "member", 10, "fixture"))["success"]
    monkeypatch.setattr(terminal_pod_manager, "TerminalPodManager",
                        Mock(side_effect=ValueError("TERMINAL_NAMESPACE environment variable must be set")))
    from utils.auth import command_gate, token_management
    monkeypatch.setattr(command_gate, "gate_command", lambda **kw: Mock(allowed=True))
    monkeypatch.setattr(token_management, "get_token_data", lambda *a, **k: {
        "tailscale_auth_key": "fixture", "ssh_private_key": "fixture", "ssh_public_key": "fixture"})
    result = json.loads(ssh.tailscale_ssh("fixture.example", "status", "member", user_id="u", session_id="s"))
    assert not result["success"]
    assert not run.called
