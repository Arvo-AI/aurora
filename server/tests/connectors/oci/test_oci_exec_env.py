"""Running one `oci` command for cloud_exec: what is accepted, its environment, its result."""

import json

import pytest

from _oci_helpers import TENANCY, USER, pem, rsa_key
from connectors.oci_connector.exec_env import (
    NO_MATCHES, NO_RESULTS, OciRefused, build_oci_env, finish_oci_result, parse_oci_command,
)
from utils.terminal.stdin_env import STDIN_ONLY

LIST = "oci compute instance list --compartment-id ocid1.compartment.oc1..aaaa"
# The server's own environment. Only PATH and USER may be copied from it.
ENVIRON = {"PATH": "/usr/local/bin:/usr/bin", "USER": "app", "HOME": "/home/app", "VAULT_TOKEN": "server-secret",
           "OCI_CLI_PROFILE": "leaked", "KUBECONFIG": "/home/app/.kube/config"}


@pytest.fixture
def blob():
    """A stored connection as the connect flow writes it: more than the CLI is given."""
    return {"tenancy_ocid": TENANCY, "user_ocid": USER, "fingerprint": "aa:bb", "region": " us-ashburn-1 ",
            "private_key": pem(rsa_key()), "default_compartment_ocid": TENANCY,
            "subscribed_regions": ["us-ashburn-1"], "compartments": []}


def _refusal(command) -> str:
    with pytest.raises(OciRefused) as refused:
        parse_oci_command(command)
    return str(refused.value)


# --- what runs -------------------------------------------------------------------

PLAIN = ["oci", "compute", "instance", "list", "--compartment-id", "ocid1.compartment.oc1..aaaa"]


def test_the_words_before_the_pipe_run_and_the_filters_are_parsed_not_run():
    argv, output = parse_oci_command(LIST + " | grep -i prod | head -5")
    assert argv == PLAIN
    assert [f.program for f in output.filters] == ["grep", "head"]
    argv, output = parse_oci_command("  " + LIST + "\n")
    assert (argv, output.filters, output.query, output.service) == (PLAIN, [], "", "compute")


def test_nothing_on_the_line_is_expanded():
    argv, output = parse_oci_command(LIST + " --display-name $OCI_CLI_KEY_CONTENT --lifecycle-state /pro*/self")
    assert argv[-3:] == ["$OCI_CLI_KEY_CONTENT", "--lifecycle-state", "/pro*/self"]
    assert output.filters == []


@pytest.mark.parametrize("command", [
    "oci compute instance list \\\n  --compartment-id ocid1.compartment.oc1..aaaa",
    "oci \\\ncompute instance list \\\r\n --compartment-id ocid1.compartment.oc1..aaaa",
    'oci compute instance list --compartment-id "ocid1.compartment\\\n.oc1..aaaa"',
])
def test_a_line_continued_with_a_backslash_is_joined_first(command):
    assert parse_oci_command(command)[0] == PLAIN


def test_a_backslash_and_newline_inside_single_quotes_are_text():
    argv, _ = parse_oci_command(LIST + " --display-name 'a\\\nb' --all")
    assert argv[-3:] == ["--display-name", "a\\\nb", "--all"]


@pytest.mark.parametrize("options", [
    " --query 'data[*].id' --output table --raw-output",
    " --query='data[*].id' --output=table --raw-output",
])
def test_the_options_that_shape_output_are_taken_off_the_command(options):
    # Wherever they stand: a root option is read anywhere on the line.
    argv, output = parse_oci_command("oci --raw-output compute instance list" + options
                                     + " --compartment-id ocid1.compartment.oc1..aaaa")
    assert argv == PLAIN
    assert (output.query, output.raw) == ("data[*].id", True)


def test_a_query_that_is_not_jmespath_is_refused_before_anything_runs():
    assert "could not read the --query value" in _refusal(LIST + " --query 'data[['")


@pytest.mark.parametrize("command, region", [(LIST, ""), (LIST + " --region eu-frankfurt-1", "eu-frankfurt-1")])
def test_the_region_a_command_names_is_reported(command, region):
    assert parse_oci_command(command)[1].region == region


@pytest.mark.parametrize("command, reason", [
    ("oci compute instance terminate --instance-id x", "'terminate' is not a read-only oci operation"),
    ("oci secrets secret-bundle get --secret-id x", "it returns a credential"),
    (LIST + " --auth instance_principal", "it passes '--auth'"),
    (LIST + " --region evil.example", "the --region value is not an Oracle Cloud region identifier"),
    ("kubectl get pods", "it starts with 'kubectl', not with oci"),
    ("OCI_CLI_PROFILE=x " + LIST, "it starts with 'OCI_CLI_PROFILE=x', not with oci"),
])
def test_a_command_that_is_not_a_plain_read_is_refused_as_read_only(command, reason):
    message = _refusal(command)
    assert message.startswith("The Oracle Cloud connector is read-only in every mode and refused this command: "
                              + reason)
    assert "Do not retry it or switch modes" in message


@pytest.mark.parametrize("command, reason", [
    (LIST + " | jq .", "'jq' is not one of them"),
    (LIST + " | sort -o /tmp/x", "sort -o is not supported"),
    (LIST + "; rm -rf /", "';' is not supported"),
    (LIST + " && oci compute instance terminate --instance-id x", "'&' is not supported"),
    (LIST + " > /tmp/out", "'>' is not supported"),
    (LIST + " --display-name $(cat /etc/passwd)", "'$(' is not supported"),
    (LIST + " --display-name `id`", "a backtick is not supported"),
    (LIST + " --display-name 'unbalanced", "unbalanced quote"),
    (" | grep x", "the command is empty before the pipe"),
])
def test_shell_syntax_is_refused_because_no_shell_runs_the_command(command, reason):
    message = _refusal(command)
    assert message.startswith("The Oracle Cloud connector refused this command: ")
    assert reason in message
    assert "--query" in message


# --- environment -----------------------------------------------------------------

def test_exact_variable_set_with_the_key_last(blob):
    env = build_oci_env(blob, ENVIRON)
    assert env == {
        "PATH": ENVIRON["PATH"],
        "USER": ENVIRON["USER"],
        "HOME": "/nonexistent",
        "OCI_CLI_USER": USER,
        "OCI_CLI_TENANCY": TENANCY,
        "OCI_CLI_FINGERPRINT": "aa:bb",
        "OCI_CLI_REGION": "us-ashburn-1",
        "OCI_CLI_AUTH": "api_key",
        "OCI_CLI_CONFIG_FILE": "/dev/null",
        "OCI_CLI_RC_FILE": "/dev/null",
        "OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING": "True",
        "OCI_CLI_KEY_CONTENT": blob["private_key"],
    }
    # The one variable delivered over stdin, and the last a consumer reaches.
    assert STDIN_ONLY == {list(env)[-1]}
    assert build_oci_env(blob, {})["PATH"] == ""


@pytest.mark.parametrize("field, label", [
    ("tenancy_ocid", "tenancy OCID"), ("user_ocid", "user OCID"), ("fingerprint", "key fingerprint"),
    ("region", "region"), ("private_key", "private key"),
])
@pytest.mark.parametrize("absent", ["delete", "   ", None])
def test_an_incomplete_connection_is_refused_before_the_cli_can_prompt(blob, field, label, absent):
    blob[field] = absent
    if absent == "delete":
        del blob[field]
    with pytest.raises(OciRefused) as refused:
        build_oci_env(blob, ENVIRON)
    assert "(missing: %s)" % label in str(refused.value)
    assert "the command was not run" in str(refused.value)
    assert "PRIVATE KEY" not in str(refused.value)


@pytest.mark.parametrize("token_data", [None, {}])
def test_no_connection_is_refused(token_data):
    with pytest.raises(OciRefused) as refused:
        build_oci_env(token_data, ENVIRON)
    assert "Oracle Cloud is not connected" in str(refused.value)
    assert "missing" not in str(refused.value)


# --- result ----------------------------------------------------------------------

def _output(suffix="", command=LIST):
    return parse_oci_command(command + suffix)[1]


INSTANCES = {"data": [{"display-name": "prod-a", "shape": "VM.Standard3.Flex"},
                      {"display-name": "dev-b", "shape": "VM.Standard.E4.Flex"}]}
PRINTED = json.dumps(INSTANCES, indent=2) + "\n"


@pytest.mark.parametrize("suffix, stdout, expected", [
    ("", json.dumps(INSTANCES), PRINTED),
    ("", "  \n", NO_RESULTS),               # the CLI prints nothing at all for an empty list
    (" | grep zzz", "", NO_RESULTS),         # nothing to filter is not "no match"
    (" | wc -l", "", "0"),                   # but a count of nothing is still a count
    (" | grep -c name", "", "0"),
    (" | grep -c name", PRINTED, "2"),
    (" | grep name | tail -1", PRINTED, '      "display-name": "dev-b",'),
    (" | grep zzz", PRINTED, NO_MATCHES),
    (" --query 'data[?shape==`none`] | [0]'", PRINTED, NO_MATCHES),  # a query that selects nothing
    (" --query 'data[*].\"display-name\"' --output table | grep prod", PRINTED, '  "prod-a",'),
    (" --query 'data[0].\"display-name\"'", PRINTED, '"prod-a"\n'),
    (" --query 'data[0].\"display-name\"' --raw-output", PRINTED, "prod-a\n"),
])
def test_a_success_is_shaped_and_filtered_in_python(suffix, stdout, expected):
    assert finish_oci_result(_output(suffix), 0, stdout, "warning") == (0, expected, "warning")


ATTACHMENT = json.dumps({"data": [{"chap-secret": "hunter2", "chap-username": "u",
                                   "metadata": {"user_data": "aHVudGVyMg=="}}]})


@pytest.mark.parametrize("suffix", [
    "",
    " --query 'data[0].\"chap-secret\"' --raw-output",              # the bare value
    " --query 'data[].{name: \"chap-secret\"}'",                    # under another name
    " --query 'data[0].metadata.user_data'",
    " --query 'data[*].*'",
    " --output table",
    " | grep -i -e secret -e user_data",
])
def test_no_shaping_brings_a_secret_value_back(suffix):
    # The CLI is run without the query, so the query only ever sees the redacted result.
    returncode, stdout, _ = finish_oci_result(
        _output(suffix, "oci compute volume-attachment list --compartment-id x"), 0, ATTACHMENT, "")
    assert returncode == 0
    assert "hunter2" not in stdout
    assert "aHVudGVyMg" not in stdout
    assert "[removed by Aurora]" in stdout


@pytest.mark.parametrize("command", [
    "oci compute instance list --help",
    "oci --version",
    "oci compute console-history get-content --instance-console-history-id x --file -",
])
def test_help_a_version_and_a_streamed_diagnostic_are_text(command):
    assert finish_oci_result(_output("", command), 0, "Usage: oci ...\n", "") == (0, "Usage: oci ...\n", "")


@pytest.mark.parametrize("command", [
    LIST,
    LIST + " --display-name --help",   # the CLI reads this --help as the display name
    "oci compute instance list -h --all",
])
def test_any_other_result_that_is_not_json_is_withheld(command):
    returncode, stdout, stderr = finish_oci_result(_output("", command), 0, "chap-secret: hunter2\n", "")
    assert (returncode, stdout) == (1, "")
    assert "not JSON" in stderr
    assert "hunter2" not in stderr


@pytest.mark.parametrize("query", [
    "data" + "|[@,@]" * 40,                             # two references to one list, forty times over
    "data" + "|[to_string(@),to_string(@)]" * 60,       # the same, as text that is really built
    "ceil(`1e999`)",                                    # an error jmespath does not call its own
])
def test_a_query_runs_apart_from_the_server_and_within_limits(query, monkeypatch):
    from connectors.oci_connector import exec_env
    monkeypatch.setattr(exec_env, "QUERY_MEMORY_BYTES", 256 * 1024 * 1024)
    monkeypatch.setattr(exec_env, "QUERY_CPU_SECONDS", 2)
    returncode, stdout, stderr = finish_oci_result(_output(" --query '%s'" % query), 0, PRINTED, "")
    assert (returncode, stdout) == (1, "")
    assert stderr.startswith("Aurora could not apply --query: it failed.")


def test_the_process_that_runs_a_query_is_given_nothing_of_the_servers(monkeypatch):
    from connectors.oci_connector import exec_env
    seen = {}
    real = exec_env.subprocess.run

    def run(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return real(argv, **kwargs)

    monkeypatch.setenv("VAULT_TOKEN", "server-secret")
    monkeypatch.setattr(exec_env.subprocess, "run", run)
    assert finish_oci_result(_output(" --query 'data[0]'"), 0, ATTACHMENT, "")[0] == 0
    assert seen["env"] == {"PATH": exec_env.os.defpath}
    assert seen["argv"][1] == "-I"                      # no PYTHON* variable, no user site, no current directory
    assert "hunter2" not in seen["input"].decode()      # it is handed the result without its secrets


def test_a_query_that_fails_on_the_data_is_an_ordinary_failure():
    result = finish_oci_result(_output(" --query 'length(data[0].shape, `1`)'"), 0, PRINTED, "")
    assert result[:2] == (1, "")
    assert result[2].startswith("Aurora could not apply --query: ")


def test_a_filter_that_cannot_finish_is_an_ordinary_failure(monkeypatch):
    from connectors.oci_connector import exec_env
    from utils.kubectl.text_filters import FilterError

    def too_large(filters, output):
        raise FilterError("the output is too large to filter")

    monkeypatch.setattr(exec_env, "apply", too_large)
    assert finish_oci_result(_output(" | grep a"), 0, PRINTED, "") == (
        1, "", "Aurora could not apply the output filter: the output is too large to filter")


@pytest.mark.parametrize("returncode, code, phrases", [
    (1, "NotAuthorizedOrNotFound", ("does not exist, or Aurora's OCI user lacks permission", "Do not retry", "policy")),
    (1, "NotAuthenticated", ("reconnect Oracle", "Do not retry", "not subscribed")),
    (1, "TooManyRequests", ("throttling", "--limit")),
    (124, "timed out after 60 seconds", ("did not finish in the time allowed", "throttling", "--limit instead of --all")),
])
def test_a_failure_not_worth_retrying_gets_advice_before_the_cli_error(returncode, code, phrases):
    stderr = 'ServiceError:\n{\n  "code": "%s",\n  "status": 400\n}\n' % code
    result = finish_oci_result(_output(" | grep a"), returncode, ATTACHMENT, stderr)
    # What a failed command had printed was never checked for secrets.
    assert result[:2] == (returncode, "")
    for phrase in phrases:
        assert phrase in result[2].split("\n\nOriginal error:\n")[0]
    assert result[2].endswith("\n\nOriginal error:\n" + stderr.strip())


def test_the_clis_advice_to_use_debug_or_interactive_mode_is_dropped():
    # Both point at what the connector refuses, so they would send the agent to a refusal.
    stderr = ('ServiceError:\n{\n    "code": "NotAuthorizedOrNotFound",\n'
              '    "logging_tips": "Please run the OCI CLI command using --debug flag",\n'
              '    "status": 404,\n'
              '    "troubleshooting_tips": "See [https://docs.oracle.com] ... run this CLI command with --debug option"\n}\n'
              'For OCI CLI commands and parameters suggestion, try the Interactive mode by typing `oci -i`.\n')
    shown = finish_oci_result(_output(), 1, "", stderr)[2]
    assert "--debug" not in shown
    assert "oci -i" not in shown
    assert '"code": "NotAuthorizedOrNotFound"' in shown
    assert '"status": 404' in shown


def test_any_other_failure_is_untouched():
    stderr = "Error: Missing option(s) --compartment-id."
    assert finish_oci_result(_output(), 2, None, stderr) == (2, "", stderr)


@pytest.mark.parametrize("command, service", [
    # A root option that takes `--query` as its value: the judge and the code
    # that removes `--query` once read this line differently.
    ("oci --request-id --query compute x apm-synthetics monitor get --monitor-id m --apm-domain-id d", "apm-synthetics"),
    # Here the CLI too would take `apm-synthetics` as the request id.
    ("oci --request-id --output compute apm-synthetics monitor get --monitor-id m --apm-domain-id d", "monitor"),
])
def test_the_words_judged_are_the_words_left_after_the_output_options_are_removed(command, service):
    with pytest.raises(OciRefused) as refused:
        parse_oci_command(command)
    assert "does not read the '%s' service" % service in str(refused.value)


@pytest.mark.parametrize("command", [
    "oci compute instance list --compartment-id x --query",
    "oci compute instance list --query --compartment-id x",
    "oci compute instance list --compartment-id x --output",
    "oci compute instance list --compartment-id x --query=",
])
def test_an_output_option_with_no_value_is_refused(command):
    # Dropped quietly, the read would run without its projection and print everything.
    with pytest.raises(OciRefused, match="needs a value"):
        parse_oci_command(command)


def test_text_that_is_not_ascii_is_printed_as_it_is_so_a_filter_finds_it():
    stdout = json.dumps({"data": [{"display-name": "café-web"}]}, ensure_ascii=False)
    assert "café-web" in finish_oci_result(_output(" | grep café"), 0, stdout, "")[1]
    assert finish_oci_result(_output(" --query 'data[0].\"display-name\"'"), 0, stdout, "")[1] == '"café-web"\n'


def test_a_result_too_large_to_parse_here_is_refused_with_advice(monkeypatch):
    import connectors.oci_connector.exec_env as exec_env
    monkeypatch.setattr(exec_env, "MAX_INPUT_CHARS", 100)
    returncode, stdout, stderr = finish_oci_result(_output(), 0, json.dumps({"data": ["x" * 200]}), "")
    assert (returncode, stdout) == (1, "")
    assert "--limit instead of --all" in stderr


@pytest.mark.parametrize("command", ["oci --output json", "--query x", "oci --query"])
def test_a_command_of_only_output_options_is_refused_and_does_not_fail(command):
    with pytest.raises(OciRefused):
        parse_oci_command(command)
