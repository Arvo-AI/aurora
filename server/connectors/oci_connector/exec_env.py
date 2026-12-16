"""Running one `oci` command for cloud_exec: what may run, its environment, its result.

No shell reads the command. The words before the first pipe are judged and then
executed as exactly that argument list (in a terminal pod each word travels
quoted, so bash passes it on unchanged), and the text filters after it are
applied in Python (utils/kubectl/text_filters.py), so no second program runs
with the signing key and nothing on the line is expanded.

The CLI is configured entirely from environment variables. The private key
travels as `OCI_CLI_KEY_CONTENT`, which the terminal layer delivers over stdin
and never on a command line (utils/terminal/stdin_env.py). HOME is a directory that does not exist and that
the runtime user cannot create: the CLI reads `~/.oci/oci_cli_rc` whenever it
exists, whatever `OCI_CLI_RC_FILE` says, and that file can set a default
endpoint. With no home there is no `~/.oci` to plant
(tests/connectors/oci/test_oci_cli_contract.py pins this against the real CLI).

Nothing in this module logs, and no value it builds may be logged.
"""

import shlex
from typing import Mapping

from utils.kubectl.text_filters import FilterError, apply, parse
from utils.security.oci_cli_grammar import oci_connector_rejection

OCI_CLI_HOME = "/nonexistent"

# The stored values every command needs, and what a user calls each.
_REQUIRED_FIELDS = {
    "tenancy_ocid": "tenancy OCID", "user_ocid": "user OCID", "fingerprint": "key fingerprint",
    "region": "region", "private_key": "private key",
}

NO_RESULTS = "(no results)"
NO_MATCHES = "(no lines matched the filter)"

_READ_ONLY = (
    "The Oracle Cloud connector is read-only in every mode and refused this command: %s. "
    "Do not retry it or switch modes; if a change is needed, give the exact command to a "
    "human to run themselves."
)
_FILTERS = (
    "The Oracle Cloud connector refused this command: %s. Shape JSON output with the CLI's "
    "own --query '<JMESPath>' instead."
)
# A failure the agent should not answer by retrying: marker in the output, advice.
_HINTS = (
    ("NotAuthenticated",
     "Oracle Cloud rejected the request signature (NotAuthenticated). Either --region names a "
     "region the tenancy is not subscribed to (use only the subscribed regions in context), or "
     "the API key was removed or replaced for Aurora's OCI user. Do not retry the same command: "
     "with a subscribed region, ask the user to reconnect Oracle Cloud from the Connectors page."),
    ("NotAuthorizedOrNotFound",
     "Oracle Cloud returned NotAuthorizedOrNotFound: the resource does not exist, or Aurora's "
     "OCI user lacks permission to read it (OCI reports both the same way). Do not retry the "
     "same command. Check the OCID and the compartment; if they are right, an administrator "
     "has to grant Aurora's group an IAM policy such as 'Allow group <aurora-group> to read "
     "<resource-family> in compartment <name>'."),
    ("TooManyRequests",
     "Oracle Cloud is throttling requests (TooManyRequests). Wait before the next call and "
     "narrow the query (one compartment, --limit, a shorter time range)."),
)
_TIMEOUT = (
    "The command timed out, possibly throttled: the OCI CLI retries internally for up to 10 "
    "minutes. Narrow the query (one compartment, --limit, a shorter time range) rather than "
    "repeating it."
)


class OciRefused(ValueError):
    """The connector will not run this command. Its text is for the agent."""


def parse_oci_command(command: str) -> tuple:
    """``(argv, filters)`` for a command the connector accepts. Raises OciRefused."""
    try:
        head, filters = parse(command.strip())
        argv = shlex.split(head)
    except ValueError as refused:  # FilterError, or an unbalanced quote
        raise OciRefused(_FILTERS % str(refused).rstrip(".")) from None
    reason = oci_connector_rejection(argv)
    if reason:
        raise OciRefused(_READ_ONLY % reason)
    return argv, filters


def build_oci_env(token_data: Mapping | None, environ: Mapping[str, str]) -> dict:
    """The complete environment for one `oci` invocation. Raises OciRefused.

    Every value the CLI needs is present before it runs: with one missing it
    offers to create a config file. Only PATH and USER come from *environ*.
    The key is the last entry, so a consumer that walks the mapping reaches the
    secret last.
    """
    data = token_data or {}
    missing = [label for field, label in _REQUIRED_FIELDS.items()
               if not (isinstance(data.get(field), str) and data[field].strip())]
    if not data or missing:
        raise OciRefused(
            "Oracle Cloud is not connected, or its connection is incomplete%s. Ask the user to "
            "connect it from the Connectors page; the command was not run."
            % (" (missing: %s)" % ", ".join(missing) if data else ""))
    return {
        "PATH": str(environ.get("PATH", "")),
        "USER": str(environ.get("USER", "")),
        "HOME": OCI_CLI_HOME,
        "OCI_CLI_USER": data["user_ocid"].strip(),
        "OCI_CLI_TENANCY": data["tenancy_ocid"].strip(),
        "OCI_CLI_FINGERPRINT": data["fingerprint"].strip(),
        "OCI_CLI_REGION": data["region"].strip(),
        "OCI_CLI_AUTH": "api_key",
        "OCI_CLI_CONFIG_FILE": "/dev/null",
        "OCI_CLI_RC_FILE": "/dev/null",
        "OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING": "True",
        "OCI_CLI_KEY_CONTENT": data["private_key"],
    }


def finish_oci_result(filters: list, returncode: int, stdout: str, stderr: str) -> tuple:
    """``(returncode, stdout, stderr)`` as the agent should see them.

    A success has its filters applied, and says so when nothing is left: the
    CLI prints nothing at all for an empty list. A failure the agent should not
    retry gets advice in front of the CLI's own error.
    """
    stdout, stderr = stdout or "", stderr or ""
    if returncode == 0:
        try:
            filtered = apply(filters, stdout) if filters else stdout
        except FilterError as refused:
            return 1, "", "Aurora could not apply the output filter: %s" % refused
        if filtered.strip():  # `wc -l` and `grep -c` answer 0 for no output
            return 0, filtered, stderr
        return 0, NO_MATCHES if stdout.strip() else NO_RESULTS, stderr
    # terminal_run reports a timeout as exit 124.
    hint = _TIMEOUT if returncode == 124 else next(
        (advice for marker, advice in _HINTS if marker in stderr or marker in stdout), None)
    return returncode, stdout, "%s\n\nOriginal error:\n%s" % (hint, stderr.strip()) if hint else stderr
