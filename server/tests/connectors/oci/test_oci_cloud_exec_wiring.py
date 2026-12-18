"""The order of the Oracle Cloud safety steps inside `cloud_exec`.

`cloud_exec_tool.py` cannot be imported in CI, so its source is read instead.
What each step does is tested where it lives (test_oci_exec_env.py,
security/test_oci_cli_grammar.py; utils/test_stdin_env.py for the key, which
the terminal layer sends over stdin whoever calls it); this pins only that
`cloud_exec` calls them, and in an order that keeps them effective.
"""

import ast
from pathlib import Path

import pytest

_SOURCE = (Path(__file__).resolve().parents[3] / "chat/backend/agent/tools/cloud_exec_tool.py").read_text(
    encoding="utf-8")
_CLOUD_EXEC = next(node for node in ast.parse(_SOURCE).body
                   if isinstance(node, ast.FunctionDef) and node.name == "cloud_exec")
_BODY = ast.get_source_segment(_SOURCE, _CLOUD_EXEC)


@pytest.mark.parametrize("earlier,later", [
    # The guardrail and the connector judge the same line, continuations joined.
    ("gated_cmd = join_continued_lines(gated_cmd)", "parse_oci_command(gated_cmd)"),
    # Refused before the guardrail (which may ask a human) and before any credential is read.
    ("parse_oci_command(gated_cmd)", "gate_command("),
    ("gate_command(", 'build_oci_env(get_token_data(user_id, "oci"), os.environ)'),
    # What runs is the argument list that was judged.
    ("exec_command = oci_argv", "result = terminal_run("),
    ("result = terminal_run(", "finish_oci_result("),
    # Ask mode judges the joined line too: background RCAs run in Ask mode.
    ("command = gated_cmd", "ModeAccessController.ensure_cloud_command_allowed("),
])
def test_steps_run_in_this_order(earlier, later):
    assert -1 < _BODY.find(earlier) < _BODY.find(later)


def test_nothing_reads_the_output_before_its_secret_values_are_removed():
    # Not a log line, not the response, not a file: `finish_oci_result` is the first reader.
    finished = "result.returncode, result.stdout, result.stderr = finish_oci_result("
    ran_to_finished = _BODY[_BODY.find("exec_command = oci_argv"):_BODY.find(finished)]
    assert "result = terminal_run(" in ran_to_finished
    assert "result.stdout" not in ran_to_finished


def test_the_output_is_never_logged():
    assert "if not oci_argv and any(keyword in command" in _BODY


def test_the_result_is_labelled_with_the_region_the_command_named():
    assert 'resource_id, auth_method = oci_output.region or isolated_env["OCI_CLI_REGION"], "api_key"' in _BODY


def test_oci_has_its_own_credential_branch():
    # The chain's bare `else` is GCP: without a branch, oci would run with GCP credentials.
    branch = next(node for node in ast.walk(_CLOUD_EXEC) if isinstance(node, ast.If)
                  and ast.unparse(node.test) == "normalized_provider == 'azure'")
    providers = []
    while len(branch.orelse) == 1 and isinstance(branch.orelse[0], ast.If):
        branch = branch.orelse[0]
        providers.append(ast.unparse(branch.test))
    assert "normalized_provider == 'oci'" in providers
