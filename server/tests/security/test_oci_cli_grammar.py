"""Oracle Cloud CLI (`oci`): the read rule, the connector rule, and how each is reached.

`oci_read_rejection` is what Ask mode asks about any `oci` command.
`oci_connector_rejection` is that plus the rules for running with a connected
tenancy's key; the connector is read-only in every mode, so it is the whole of
its write protection. Both judge the words of one invocation, so the tables
below are split with shlex, the way the connector splits what it runs.
"""
import shlex

import pytest

from utils.security.oci_cli_grammar import (
    OCI_CREDENTIAL_WORDS,
    oci_connector_rejection,
    oci_read_rejection,
)
from utils.security.read_only_classifier import CREDENTIAL_WORDS, describe_rejection

C = "--compartment-id ocid1.compartment.oc1..aaaa"
_CREDENTIAL = "it returns a credential, key, secret or token"
_IDENTITY = "which would change the identity or endpoint"
_LOCAL_FILE = "it names a local file with"
_STORED = "it downloads stored content"

READS = [
    f"oci compute instance list {C}",
    "oci compute instance get --instance-id ocid1.instance.oc1.iad.aaaa",
    f"oci compute instance list-vnics {C}",
    "oci os ns get",
    "oci os object head -bn b --name k",
    "oci os object list -bn b -ns n --limit -1",
    "oci lb backend-set-health get --load-balancer-id x --backend-set-name b",
    f"oci monitoring alarm-status list-alarms-status {C}",
    "oci search resource structured-search --query-text 'query all resources'",
    "oci search resource free-text-search --text web",
    ("oci logging-search search-logs --search-query 'search \"ocid1.compartment.oc1..a\" | where level = 5' "
     "--time-start 2026-12-16T00:00:00Z --time-end 2026-12-16T01:00:00Z"),
    # The main metrics read and the usage read: neither leads with a generic read verb.
    (f"oci monitoring metric-data summarize-metrics-data {C} --namespace oci_lbaas "
     "--query-text 'HttpRequests[1m]{resourceId = \"ocid1.loadbalancer.oc1..a\"}.sum()'"),
    "oci usage-api usage-summary request-summarized-usages --tenant-id t --granularity DAILY",
    # Root options anywhere on the line, with or without a value.
    f"oci --region sa-saopaulo-1 compute instance list {C}",
    f"oci compute --no-retry instance list {C} --region=us-gov-ashburn-1 --all",
    f"oci compute instance list {C} --output table --query 'data[?\"lifecycle-state\"==`RUNNING`].id'",
    f"oci compute instance list {C} --max-retries 2 --read-timeout 30 --region eu-dcc-milan-1",
    "oci --version",
    "oci -h",
    # An option value is never read as part of the command, and never expanded.
    f"oci compute instance list {C} --display-name terminate",
    f"oci audit event list {C} --query delete",
    f"oci compute instance list {C} --display-name '$OCI_CLI_KEY_CONTENT'",
    # Diagnostic streams; `--file -` prints the body instead of writing a file.
    "oci compute console-history get-content --instance-console-history-id x --file -",
    "oci dns zone get-zone-content --zone-name-or-id example.com --file=-",
]

# (command, a phrase of the reason). Not reads, for Ask mode and the connector alike.
NOT_READS = [
    # An unknown boolean root option used to swallow the action after it.
    ("oci logging log-group --no-retry delete --log-group-id x --force", "'delete' is not a read-only oci operation"),
    ("oci logging log --raw-output update --log-id x", "'update' is not a read-only"),
    # A resource named after a read verb used to satisfy the read check.
    ("oci logging log-group change-compartment --log-group-id x", "'change-compartment' is not a read-only"),
    ("oci log-analytics namespace offboard --namespace-name n", "'offboard' is not a read-only"),
    # `export` and `query` are generic read verbs; here they write.
    ("oci compute image export to-object --image-id x -bn b --name n", "'to-object' is not a read-only"),
    ("oci nosql query execute --statement 'DELETE FROM t'", "'execute' is not a read-only"),
    ("oci compute instance action --action STOP --instance-id x", "'action' is not a read-only"),
    ("oci os object put -bn b --file /etc/hostname", "'put' is not a read-only"),
    ("oci kms crypto decrypt --key-id x --ciphertext y", "'decrypt' is not a read-only"),
    # The action is the last word of the path and a whole read word.
    ("oci compute instance list terminate --instance-id x", "'terminate' is not a read-only"),
    ("oci compute instance relist --instance-id x", "'relist' is not a read-only"),
    # `--dry-run` does not clear a write (help right after the path does: nothing runs).
    ("oci compute instance terminate --instance-id x --dry-run", "'terminate' is not a read-only"),
    # The CLI's own state, arbitrary requests, credential minting, the kubeconfig write.
    ("oci setup config", "'config' is not a read-only"),
    ("oci session authenticate --region us-ashburn-1", "'authenticate' is not a read-only"),
    ("oci raw-request --http-method GET --target-uri https://iaas.us-ashburn-1.oraclecloud.com/20160918/instances",
     "'raw-request' is not a read-only"),
    ("oci ce cluster generate-token --cluster-id x", "'generate-token' is not a read-only"),
    ("oci db autonomous-database generate-wallet --autonomous-database-id x --file w.zip", "'generate-wallet'"),
    ("oci ce cluster create-kubeconfig --cluster-id x --file ~/.kube/config", "'create-kubeconfig' is not a read-only"),
    ("oci", "no oci operation was found"),
    ("oci --no-retry", "no oci operation was found"),
    ("oci --version --all", "no oci operation was found"),
    # A leading assignment, or some other program called oci.
    (f"HTTPS_PROXY=http://example.test oci compute instance list {C}", "it starts with 'HTTPS_PROXY="),
    ("/tmp/bin/oci compute instance list", "it starts with '/tmp/bin/oci'"),
    # Reads by name that hand back credential material.
    ("oci compute instance get-windows-initial-creds --instance-id x", _CREDENTIAL),
    ("oci certificates certificate-bundle get --certificate-id x", _CREDENTIAL),
    ("oci secrets secret-bundle get --secret-id x", _CREDENTIAL),
    ("oci vault secret list --compartment-id x", _CREDENTIAL),
    ("oci iam auth-token list --user-id x", _CREDENTIAL),
    ("oci iam customer-secret-key list --user-id x", _CREDENTIAL),
    ("oci network ip-sec-psk get --ipsc-id x --tunnel-id y", _CREDENTIAL),
    ("oci db autonomous-database-wallet get --autonomous-database-id x", _CREDENTIAL),
    ("oci resource-manager stack get-stack-tf-state --stack-id x --file -", _CREDENTIAL),
    ("oci resource-manager job get-job-tf-config --job-id x --file -", _CREDENTIAL),
    ("oci network ip-sec-connection get-config --ipsc-id x", _CREDENTIAL),
    ("oci network cpe get-ipsec-device-config-content --cpe-id x", _CREDENTIAL),
    ("oci network tunnel-cpe-device-config get-tunnel-cpe-device-config-content --ipsc-id x --tunnel-id y",
     _CREDENTIAL),
    ("oci data-safe crypto-assessment list-crypto-assessment-wallets --compartment-id x", _CREDENTIAL),
    ("oci resource-manager job get-detailed-log-content --job-id x", _CREDENTIAL),
    # Reads by name that take or return stored data.
    ("oci os object get -bn b --name k --file -", "it downloads the contents of a stored object"),
    ("oci queue messages get-messages --queue-id x", "it consumes messages from a queue"),
    ("oci streaming stream message get --stream-id x --cursor y", "it reads the messages of a stream"),
    ("oci nosql row get --table-name-or-id t --key '[\"id=1\"]'", "it returns a stored table row"),
    ("oci devops repository get-repo-file-lines --repository-id x --revision main --file-path a.py",
     "it returns the source code of a repository"),
    ("oci devops repository list-commit-diffs --repository-id x --base-version a --target-version b",
     "it returns the source code of a repository"),
    ("oci data-science model get-artifact-content --model-id x --file -", _STORED),
    ("oci devops repository get-object-content --repository-id x --sha y --file=-", _STORED),
    # Named like reads, but they start work: the CLI sends each as a POST that is not a query.
    ("oci generative-ai-inference summarize-text-result summarize-text --input x --compartment-id y",
     "it runs an AI model"),
    ("oci vn-monitoring path-analysis get-path-analysis-adhoc --compartment-id x --protocol 6",
     "it starts a network path analysis"),
    ("oci rover node get-certificate --node-id x --output-file-path /home/appuser/.bashrc",
     "it talks to a Roving Edge device"),
    # Local files, to write or to read.
    ("oci compute console-history get-content --instance-console-history-id x --file /tmp/out", _LOCAL_FILE),
    ("oci dns zone get-zone-content --zone-name-or-id z --file=zone.txt", _LOCAL_FILE),
    ("oci compute console-history get-content --instance-console-history-id x --file", _LOCAL_FILE),
    ("oci os object head -bn b --name k --encryption-key-file key.b64", _LOCAL_FILE),
    # Names a later CLI version might add are refused by their shape.
    (f"oci compute instance list {C} --export-dir=out", _LOCAL_FILE),
    (f"oci compute instance list {C} --dump-directory out", _LOCAL_FILE),
    (f"oci compute instance list {C} --from-json args.json", "'--from-json' reads the command's parameters"),
    (f"oci compute instance list {C} --display-name FILE:///etc/hostname", "from a local file ('file://')"),
    ("oci compute instance list --from-json file://args.json", "from a local file ('file://')"),
]

# Refused everywhere: by the connector, which holds the tenancy's key, and in
# Ask mode, where `--auth instance_principal` would act as the host Aurora runs on.
IDENTITY_SWITCHES = [
    (f"oci compute instance list {C} --auth instance_principal", "it passes '--auth', " + _IDENTITY),
    (f"oci --auth-purpose=x compute instance list {C}", "it passes '--auth-purpose', " + _IDENTITY),
    (f"oci compute instance list {C} --profile OTHER", "it passes '--profile', " + _IDENTITY),
    (f"oci compute instance list {C} --config-file /tmp/c", "it passes '--config-file', " + _IDENTITY),
    (f"oci compute instance list {C} --cli-rc-file=/tmp/rc", "it passes '--cli-rc-file', " + _IDENTITY),
    (f"oci compute instance list {C} --defaults-file /tmp/rc", "it passes '--defaults-file', " + _IDENTITY),
    (f"oci compute --endpoint https://example.test instance list {C}", "it passes '--endpoint', " + _IDENTITY),
    (f"oci compute instance list {C} --federation-endpoint https://example.test", "'--federation-endpoint'"),
    (f"oci compute instance list {C} --cert-bundle /tmp/ca.pem", "it passes '--cert-bundle', " + _IDENTITY),
    (f"oci compute instance list {C} --proxy http://example.test:3128", "it passes '--proxy', " + _IDENTITY),
    (f"oci -i compute instance list {C}", "it passes '-i', which starts an interactive prompt"),
    (f"oci compute instance list {C} --cli-auto-prompt", "which starts an interactive prompt"),
    (f"oci compute instance list {C} --debug", "whose debug output includes signed request headers"),
    (f"oci -d compute instance list {C}", "it passes '-d', whose debug output"),
    # Both fetch a page from a site that is not Oracle Cloud's API (pypi.org, github.com).
    (f"oci --latest-version compute instance list {C}", "it passes '--latest-version', which contacts"),
    (f"oci compute instance list {C} --release-info", "it passes '--release-info', which contacts"),
    # Click reads `-dc` at the root as `-d` (debug) and passes `-c` on.
    ("oci compute instance list -dc ocid1.compartment.oc1..aaaa", "'-dc' would be read as bundled"),
    ("oci compute instance list -ci ocid1.compartment.oc1..aaaa", "'-ci' would be read as bundled"),
    # The CLI puts an unknown region into the hostname as it is.
    (f"oci compute instance list {C} --region example.test/x", "the --region value is not"),
    (f"oci compute instance list {C} --region=us-ashburn-1.example.test", "the --region value is not"),
    (f"oci compute instance list {C} --region IAD", "the --region value is not"),
    (f"oci compute instance list {C} --region ''", "the --region value is not"),
    (f"oci compute instance list {C} --region", "the --region value is not"),
    (f"oci --region us-ashburn-1 compute instance list {C} --region 169.254.169.254", "the --region value is not"),
]


@pytest.mark.parametrize("command", READS)
def test_reads_are_allowed_in_ask_mode(command):
    assert describe_rejection(command) == ""


@pytest.mark.parametrize("command", READS)
def test_reads_are_run_by_the_connector(command):
    assert oci_connector_rejection(shlex.split(command)) == ""


@pytest.mark.parametrize("command,phrase", NOT_READS)
def test_what_is_not_a_read_is_refused_in_ask_mode(command, phrase):
    assert phrase in describe_rejection(command)


@pytest.mark.parametrize("command,phrase", NOT_READS)
def test_what_is_not_a_read_is_refused_by_the_connector(command, phrase):
    assert phrase in oci_connector_rejection(shlex.split(command))


@pytest.mark.parametrize("command,phrase", IDENTITY_SWITCHES)
def test_identity_and_endpoint_switches_are_refused_by_the_connector(command, phrase):
    assert phrase in oci_connector_rejection(shlex.split(command))


@pytest.mark.parametrize("command,phrase", IDENTITY_SWITCHES)
def test_identity_and_endpoint_switches_are_refused_in_ask_mode(command, phrase):
    assert phrase in oci_read_rejection(shlex.split(command))
    assert phrase in describe_rejection(command)


@pytest.mark.parametrize("command", [
    "oci compute --help", "oci compute instance -h", "oci compute instance terminate --help", "oci --help",
])
def test_help_on_any_command_path_is_a_read(command):
    # The CLI prints help and runs nothing, so the agent can look one level down.
    assert describe_rejection(command) == ""
    assert oci_connector_rejection(shlex.split(command)) == ""


@pytest.mark.parametrize("command", [
    "oci compute instance terminate --instance-id x --help",  # an option first: the word may be its value
    "oci --region us-ashburn-1 compute instance terminate --help",
])
def test_help_is_recognised_only_right_after_the_command_path(command):
    assert "not a read-only oci operation" in describe_rejection(command)


@pytest.mark.parametrize("command", [
    "oci integration integration-instance list --compartment-id x",
    "oci goldengate deployment list --compartment-id x",
    "oci goldengate connection get --connection-id x",
    "oci sch service-connector list --compartment-id x",
    "oci disaster-recovery dr-protection-group list --compartment-id x",
    "oci disaster-recovery dr-plan-execution get --dr-plan-execution-id x",
])
def test_integration_pipelines_and_failover_are_read_by_the_connector(command):
    assert oci_connector_rejection(shlex.split(command)) == ""


@pytest.mark.parametrize("command", [
    # Reads, each returning a secret under a field name that does not say so.
    "oci database-migration connection get --connection-id x",             # ssh-key
    "oci apm-synthetics monitor get --apm-domain-id d --monitor-id m",     # request bodies and headers
    "oci identity-domains my-device get --my-device-id d",                 # a TOTP seed
    "oci data-integration connection get --workspace-id w --connection-key k",
    "oci instance-agent command get --command-id x --compartment-id c",    # the script itself
    "oci a-service-of-a-later-cli thing list",
])
def test_a_read_in_a_service_nobody_has_checked_is_a_read_the_connector_does_not_run(command):
    argv = shlex.split(command)
    assert oci_read_rejection(argv) == ""
    assert "its results have not been checked for secrets" in oci_connector_rejection(argv)


def test_a_write_in_such_a_service_is_refused_as_a_write():
    # The agent is told what is wrong with the command, not which service it is in.
    assert "not a read-only oci operation" in oci_connector_rejection(
        shlex.split("oci data-integration workspace delete --workspace-id w"))


def test_a_region_is_matched_whole():
    """`$` lets a final newline by, and the CLI puts the region into the hostname as it is."""
    for region in ("us-ashburn-1\n", "us-ashburn-\u0661"):  # a newline; an Arabic-Indic digit one
        argv = ["oci", "iam", "region", "list", "--region", region]
        assert "the --region value is not" in oci_connector_rejection(argv)


def test_oci_credential_words_cover_the_generic_ones():
    assert CREDENTIAL_WORDS <= OCI_CREDENTIAL_WORDS


# ---------------------------------------------------------------------------
# Ask mode judges a shell line: the first segment by the grammar, the rest by
# the classifier's own rules.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("command", [
    f"oci audit event list {C} --all | grep -i delete",
    f"oci compute instance list {C} --query 'data[].shape' | sort | uniq -c | head -5",
    f"oci compute instance list {C} | jq '.data[].id'",
])
def test_ask_mode_allows_a_read_piped_into_text_filters(command):
    assert describe_rejection(command) == ""


@pytest.mark.parametrize("command,phrase", [
    (f"oci compute instance list {C} | bash", "piped into 'bash'"),
    (f"oci compute instance list {C} && oci compute instance terminate --instance-id x", "piped into 'oci'"),
    (f"oci compute instance list {C} ; rm -rf /tmp/x", "piped into 'rm'"),
    (f"oci compute instance list {C} --display-name $(id)", "piped into 'id'"),
    (f"oci compute instance list {C} > /tmp/out", "it redirects with '>'"),
    ("oci compute instance terminate --instance-id x | grep id", "'terminate' is not a read-only"),
    ("command oci log-analytics namespace offboard --namespace-name n", "'command' runs another command"),
    ("flock /tmp/l oci logging log-group list", "'flock' runs another command"),
    ("oci compute instance list 'unbalanced", "quot"),
])
def test_ask_mode_refuses_a_line_that_is_more_than_a_read(command, phrase):
    assert phrase in describe_rejection(command)


@pytest.mark.parametrize("command,expected", [
    ("aws logs describe-log-groups", ""),
    ("ovhcloud cloud project list", ""),
    ("kubectl get pods | bash", "its output is piped into 'bash', which is not a text filter"),
])
def test_other_clis_are_judged_as_before(command, expected):
    assert describe_rejection(command) == expected


def test_a_read_written_over_two_lines_is_a_read_once_joined():
    # cloud_exec joins the line before Ask mode judges it; unjoined, the newline ends the command.
    from connectors.oci_connector.exec_env import join_continued_lines
    command = "oci compute instance list \\\n  --compartment-id ocid1.compartment.oc1..aaaa"
    assert describe_rejection(join_continued_lines(command)) == ""


@pytest.mark.parametrize("wrapper", ["busybox", "systemd-run", "prlimit", "firejail"])
def test_a_launcher_that_runs_its_argument_is_refused_as_the_leading_program(wrapper):
    assert describe_rejection(f"{wrapper} oci compute instance list -c x")
