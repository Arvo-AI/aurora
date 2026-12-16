"""What the OCI connector assumes about the real `oci` CLI (3.99.0).

Skipped without the CLI (`oci` on PATH and /opt/oci-cli/bin/python, as the
production images install it). Requests go to a stub on 127.0.0.1 and never to
Oracle; the suite is meant to run with no network at all.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest

from _oci_cli_stub import (
    KEY_ID, StubApi, cli_available, cli_python, parse_authorization, run_oci, sdk_sign,
    signing_key_id, token_blob,
)
from connectors.oci_connector.exec_env import OCI_CLI_HOME, build_oci_env
from connectors.oci_connector.signer import signed_get_headers
from utils.security.oci_cli_grammar import (
    ROOT_BOOLEAN_OPTIONS, ROOT_VALUE_OPTIONS, STREAMED_READS, oci_read_rejection,
)

pytestmark = pytest.mark.skipif(
    not cli_available(), reason="the oci CLI (/opt/oci-cli) is not installed here"
)

# The root options with their arity, then every command with whether it takes a
# positional argument and which of its options the CLI opens as a file.
_DUMP_COMMANDS = """
import json, click
from oci_cli import dynamic_loader
from oci_cli.cli_root import cli
dynamic_loader.load_all_services()
commands = []
def walk(command, path):
    if isinstance(command, click.Group):
        context = click.Context(command)
        for name in command.list_commands(context):
            child = command.get_command(context, name)
            if child is not None:
                walk(child, path + [name])
        return
    commands.append([path, any(isinstance(p, click.Argument) for p in command.params),
                     [o for p in command.params if isinstance(p, click.Option)
                      and isinstance(p.type, (click.File, click.Path)) for o in p.opts]])
walk(cli, [])
print(json.dumps({"root": [[list(p.opts) + list(p.secondary_opts), bool(getattr(p, "is_flag", False))]
                           for p in cli.params], "commands": commands}))
"""


@pytest.fixture(scope="module")
def cli():
    return cli_python(_DUMP_COMMANDS)


@pytest.fixture
def stub():
    api = StubApi()
    yield api
    api.close()


@pytest.fixture
def env():
    return build_oci_env(token_blob(), os.environ)


# --- The grammar's tables (utils/security/oci_cli_grammar.py) ---


@pytest.mark.parametrize("is_flag,table", [(False, ROOT_VALUE_OPTIONS), (True, ROOT_BOOLEAN_OPTIONS)],
                         ids=["value", "boolean"])
def test_root_option_table_matches_the_installed_cli(cli, is_flag, table):
    # The arity matters: a boolean taken as value-taking would swallow the action after it.
    installed = {name for names, flag in cli["root"] if flag == is_flag for name in names}
    assert installed == set(table)


def test_no_command_takes_a_positional_argument(cli):
    # So the leading run of plain words is the command path, and its last word the action.
    assert [path for path, positional, _ in cli["commands"] if positional] == []


def _reads_with_file_options(cli):
    return [(path, names) for path, _, names in cli["commands"]
            if names and oci_read_rejection(["oci", *path]) == ""]


def test_every_file_option_of_a_read_is_treated_as_a_file(cli):
    missed = [(path, name) for path, names in _reads_with_file_options(cli) for name in names
              if "names a local file" not in oci_read_rejection(["oci", *path, name, "x"])]
    assert missed == []


def test_the_reads_that_may_stream_a_body_are_the_named_ones(cli):
    streamed = {tuple(path) for path, names in _reads_with_file_options(cli)
                if "--file" in names and oci_read_rejection(["oci", *path, "--file", "-"]) == ""}
    assert streamed == set(STREAMED_READS)


# --- The environment (connectors/oci_connector/exec_env.py) ---


def test_product_environment_signs_a_request_and_leaves_no_home_directory(stub, env):
    result = run_oci(["iam", "region", "list", "--endpoint", stub.url], env)
    assert result.returncode == 0, result.stderr
    assert signing_key_id(stub.seen[0]) == KEY_ID
    assert "[Y/n]" not in result.stdout + result.stderr  # no offer to create a config file
    assert not os.path.exists(OCI_CLI_HOME)


def test_an_rc_file_under_home_redirects_signed_requests(stub, env, tmp_path):
    """Why HOME does not exist: a `[DEFAULT]` endpoint in ~/.oci/oci_cli_rc takes the signed
    request although OCI_CLI_RC_FILE is /dev/null and the command names no endpoint."""
    (tmp_path / ".oci").mkdir()
    (tmp_path / ".oci" / "oci_cli_rc").write_text(f"[DEFAULT]\nendpoint = {stub.url}\n")
    result = run_oci(["iam", "region", "list", "--no-retry"], {**env, "HOME": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    assert signing_key_id(stub.seen[0]) == KEY_ID


def test_the_runtime_user_cannot_create_the_home_directory():
    if os.geteuid() == 0:
        pytest.skip("root can create any directory")
    with pytest.raises(OSError):
        os.mkdir(OCI_CLI_HOME)


@pytest.mark.parametrize("option", ["--AUTH", "--aut", "--endp"])
def test_option_names_are_exact(stub, env, option):
    # The connector refuses `--auth` and `--endpoint` by exact name, so the CLI must not
    # accept another spelling of them.
    result = run_oci(["iam", "region", "list", "--endpoint", stub.url, option, "x"], env)
    assert result.returncode == 2
    assert stub.seen == []


# --- The in-house signer (connectors/oci_connector/signer.py) ---


def test_in_house_signer_is_byte_identical_to_the_sdk_signer():
    url = ("https://identity.us-ashburn-1.oci.oraclecloud.com/20160918/compartments"
           "?compartmentId=ocid1.tenancy.oc1..aaaa&limit=100&accessLevel=ACCESSIBLE")
    ours = signed_get_headers(url, KEY_ID, token_blob()["private_key"],
                              datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc))
    sdk = sdk_sign(url, ours["date"], ["(request-target)", "host", "date"])
    # Same fields and signature (PKCS#1 v1.5 is deterministic); only their order in the header differs.
    assert (sdk["date"], sdk["host"], parse_authorization(sdk["authorization"])) == \
           (ours["date"], ours["host"], parse_authorization(ours["authorization"]))
