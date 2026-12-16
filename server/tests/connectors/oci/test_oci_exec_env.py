"""Running one `oci` command for cloud_exec: what is accepted, its environment, its result."""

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

def test_the_words_before_the_pipe_run_and_the_filters_are_parsed_not_run():
    argv, filters = parse_oci_command(LIST + " --query 'data[*].\"display-name\"' | grep -i prod | head -5")
    assert argv == ["oci", "compute", "instance", "list", "--compartment-id", "ocid1.compartment.oc1..aaaa",
                    "--query", 'data[*]."display-name"']
    assert [f.program for f in filters] == ["grep", "head"]
    assert parse_oci_command("  " + LIST + "\n") == (argv[:6], [])


def test_nothing_on_the_line_is_expanded():
    argv, filters = parse_oci_command(LIST + " --display-name $OCI_CLI_KEY_CONTENT --lifecycle-state /pro*/self")
    assert argv[-3:] == ["$OCI_CLI_KEY_CONTENT", "--lifecycle-state", "/pro*/self"]
    assert filters == []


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

def _filters(pipeline):
    return parse_oci_command(LIST + pipeline)[1]


@pytest.mark.parametrize("pipeline, stdout, expected", [
    ("", '{"data": []}\n', '{"data": []}\n'),
    ("", "  \n", NO_RESULTS),               # the CLI prints nothing at all for an empty list
    (" | grep zzz", "", NO_RESULTS),         # nothing to filter is not "no match"
    (" | wc -l", "", "0"),                   # but a count of nothing is still a count
    (" | grep -c b", "", "0"),
    (" | grep -c b", "a\nb\nb\n", "2"),
    (" | grep b | tail -1", "a\nb1\nb2", "b2"),
    (" | grep zzz", "a\nb\n", NO_MATCHES),
])
def test_a_success_has_its_filters_applied_in_python(pipeline, stdout, expected):
    assert finish_oci_result(_filters(pipeline), 0, stdout, "warning") == (0, expected, "warning")


def test_a_filter_that_cannot_finish_is_an_ordinary_failure(monkeypatch):
    from connectors.oci_connector import exec_env
    from utils.kubectl.text_filters import FilterError

    def too_large(filters, output):
        raise FilterError("the output is too large to filter")

    monkeypatch.setattr(exec_env, "apply", too_large)
    assert finish_oci_result(_filters(" | grep a"), 0, "a\n", "") == (
        1, "", "Aurora could not apply the output filter: the output is too large to filter")


@pytest.mark.parametrize("returncode, code, phrases", [
    (1, "NotAuthorizedOrNotFound", ("does not exist, or Aurora's OCI user lacks permission", "Do not retry", "policy")),
    (1, "NotAuthenticated", ("reconnect Oracle", "Do not retry", "not subscribed")),
    (1, "TooManyRequests", ("throttling", "--limit")),
    (124, "timed out after 60 seconds", ("possibly throttled", "10 minutes", "Narrow the query")),
])
def test_a_failure_not_worth_retrying_gets_advice_before_the_cli_error(returncode, code, phrases):
    stderr = 'ServiceError:\n{\n  "code": "%s",\n  "status": 400\n}\n' % code
    result = finish_oci_result(_filters(" | grep a"), returncode, "partial", stderr)
    assert result[:2] == (returncode, "partial")  # a failure is never filtered
    for phrase in phrases:
        assert phrase in result[2].split("\n\nOriginal error:\n")[0]
    assert result[2].endswith("\n\nOriginal error:\n" + stderr.strip())


def test_any_other_failure_is_untouched():
    stderr = "Error: Missing option(s) --compartment-id."
    assert finish_oci_result([], 2, None, stderr) == (2, "", stderr)
