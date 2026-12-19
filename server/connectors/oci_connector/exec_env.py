"""Running one `oci` command for cloud_exec: what may run, its environment, its result.

No shell reads the command. The words before the first pipe are judged and then
executed as that argument list (in a terminal pod each word travels quoted, so
bash passes it on unchanged), and the text filters after it are applied in
Python (utils/kubectl/text_filters.py), so no second program runs with the
signing key and nothing on the line is expanded.

One thing is taken off the list before it is judged: `--query`, `--output` and
`--raw-output`. The CLI then prints its whole JSON result, Aurora removes the
secret values from it (redact.py) and applies the query itself. Left to the
CLI, a query could rename a secret field or return its bare value, and nothing
after that could tell it was one. The query runs in a child process with a
memory, time and output limit: a short query can ask for a result of any size
(`data|[@,@]|[@,@]|...` doubles at every step), and this process is the server.

The CLI is configured entirely from environment variables. The private key
travels as `OCI_CLI_KEY_CONTENT`, which the terminal layer delivers over stdin
and never on a command line (utils/terminal/stdin_env.py). HOME is a directory that does not exist and that
the runtime user cannot create: the CLI reads `~/.oci/oci_cli_rc` whenever it
exists, whatever `OCI_CLI_RC_FILE` says, and that file can set a default
endpoint. With no home there is no `~/.oci` to plant
(tests/connectors/oci/test_oci_cli_contract.py pins this against the real CLI).

Nothing in this module logs, and no value it builds may be logged.
"""

import json
import os
import re
import shlex
import subprocess
import sys
from typing import Mapping, NamedTuple

import jmespath

from connectors.oci_connector.redact import redact
from utils.kubectl.text_filters import MAX_INPUT_CHARS, FilterError, apply, parse
from utils.security.oci_cli_grammar import (
    OUTPUT_FLAG, STREAMED_READS, oci_connector_rejection, parse_oci, split_output_options,
)

OCI_CLI_HOME = "/nonexistent"

# The stored values every command needs, and what a user calls each.
_REQUIRED_FIELDS = {
    "tenancy_ocid": "tenancy OCID", "user_ocid": "user OCID", "fingerprint": "key fingerprint",
    "region": "region", "private_key": "private key",
}

NO_RESULTS = "(no results)"
NO_MATCHES = "(nothing matched the query or filter)"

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
     "has to grant Aurora's group an IAM policy such as 'Allow group aurora-readonly to read "
     "RESOURCE-FAMILY in compartment COMPARTMENT-NAME' (aurora-readonly is the group the "
     "setup guide uses)."),
    ("TooManyRequests",
     "Oracle Cloud is throttling requests (TooManyRequests). Wait before the next call and "
     "narrow the query (one compartment, --limit, a shorter time range)."),
)
# Lines of the CLI's own advice that point at what the connector refuses
# (`--debug`, `oci -i`), so the agent would only be sent to a refusal.
_CLI_TIPS = re.compile(
    r'^ {0,8}"(?:logging_tips|troubleshooting_tips)": [^\n]{0,2000}\n'
    r'|^For OCI CLI commands and parameters suggestion[^\n]{0,500}\n?', re.M)
_TIMEOUT = (
    "The command did not finish in the time allowed: its result is large, or Oracle Cloud is "
    "throttling requests and the CLI is waiting to retry. Narrow the query (one compartment, "
    "--limit instead of --all, a shorter time range) rather than repeating it."
)
_TOO_LARGE = (
    "The command succeeded, but its result is larger than %d MB, so Aurora did not read it. "
    "Narrow the query: one compartment, --limit instead of --all, a shorter time range."
    % (MAX_INPUT_CHARS // 1_000_000)
)


class OciRefused(ValueError):
    """The connector will not run this command. Its text is for the agent."""


class OciOutput(NamedTuple):
    """What Aurora does to a command's result before the agent sees it."""
    filters: list          # the text filters after a pipe
    query: str = ""        # the --query expression, applied after the secret values are gone
    raw: bool = False      # --raw-output: a string result is printed without quotes
    service: str = ""      # first word of the command path, for the redaction
    text: bool = False     # the result is not JSON: a streamed diagnostic, help, a version
    region: str = ""       # the command's --region, when it names one


def join_continued_lines(command: str) -> str:
    """*command* without its backslash-newline pairs, as a shell would read it.

    Inside single quotes the pair is literal text and stays. cloud_exec joins
    the command before anything judges it: the org's command policy matches
    its rules against one line, and would refuse a continued read.
    """
    command = command.replace("\r\n", "\n")
    out, quote, i = [], "", 0
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'":
            pair = command[i:i + 2]
            if pair != "\\\n":
                out.append(pair)
            i += 2
            continue
        if ch == quote:
            quote = ""
        elif not quote and ch in "'\"":
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def parse_oci_command(command: str) -> tuple:
    """``(argv to run, OciOutput)`` for a command the connector accepts. Raises OciRefused.

    The output options are taken off first and the words that are left are the
    ones judged, so no reading of `--query` can make the command that runs
    differ from the one that was judged.
    """
    try:
        head, filters = parse(join_continued_lines(command).strip())
        # `--output table` is dropped with the rest: the result is always JSON.
        argv, shaping = split_output_options(shlex.split(head))
    except ValueError as refused:  # FilterError, or an unbalanced quote
        raise OciRefused(_FILTERS % str(refused).rstrip(".")) from None
    reason = oci_connector_rejection(argv)
    if reason:
        raise OciRefused(_READ_ONLY % reason)
    query = shaping.get("--query") or ""
    try:
        if query:
            jmespath.compile(query)
    except (RecursionError, TypeError, ValueError):  # JMESPathError is a ValueError
        raise OciRefused("The Oracle Cloud connector could not read the --query value as a "
                         "JMESPath expression. Correct it, or leave --query out.") from None
    parsed = parse_oci(argv)
    # Help is recognised only as `oci <command path> --help`, nothing else on
    # the line: after any other option the word could be that option's value,
    # and the output a real result.
    asks_for_help = argv[1:-1] == list(parsed.path) and argv[-1] in ("-h", "--help", "-?")
    text = not parsed.path or parsed.path in STREAMED_READS or asks_for_help
    return argv, OciOutput(filters, query, bool(shaping.get(OUTPUT_FLAG)),
                           parsed.path[0] if parsed.path else "", text,
                           dict(parsed.root).get("--region") or "")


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


# The --query of a command, run by a child process: this text is its program.
# argv: where jmespath is installed, then the limits on memory (bytes), CPU
# (seconds) and output (characters). stdin: {"query", "raw", "data"} as JSON.
# Exit 3 is a query the data does not fit (reason on stderr), 4 a result over
# the output limit; killed or out of memory is anything else.
_QUERY_PROGRAM = r"""
import json, resource, sys
memory, seconds, limit = int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
sys.path.append(sys.argv[1])
import jmespath
from jmespath.exceptions import JMESPathError
job = json.loads(sys.stdin.buffer.read())
try:
    found = jmespath.search(job["query"], job["data"])
except JMESPathError as refused:
    sys.stderr.write(str(refused)[:300])
    sys.exit(3)
if found is not None:
    text = found if job["raw"] and isinstance(found, str) else json.dumps(
        found, indent=2, allow_nan=False, ensure_ascii=False)
    if len(text) > limit:
        sys.exit(4)
    sys.stdout.buffer.write((text + "\n").encode("utf-8"))
"""
QUERY_MEMORY_BYTES = 768 * 1024 * 1024
QUERY_CPU_SECONDS = 5
QUERY_WALL_SECONDS = 20
# A query can repeat what it selects, so its result may be larger than the
# CLI's output, within reason.
QUERY_OUTPUT_FLOOR = 1_000_000


class QueryFailed(ValueError):
    """The --query could not be applied. Its text is for the agent."""


class _TooLarge(ValueError):
    """A result too large to parse in this process."""


def _query(expression: str, raw: bool, data) -> str:
    """What the JMESPath *expression* selects from *data*, as the CLI would print it. Raises QueryFailed."""
    job = json.dumps({"query": expression, "raw": raw, "data": data}, ensure_ascii=False)
    try:
        child = subprocess.run(
            [sys.executable, "-I", "-c", _QUERY_PROGRAM, os.path.dirname(os.path.dirname(jmespath.__file__)),
             str(QUERY_MEMORY_BYTES), str(QUERY_CPU_SECONDS), str(QUERY_OUTPUT_FLOOR + 2 * len(job))],
            input=job.encode("utf-8"), capture_output=True, timeout=QUERY_WALL_SECONDS,
            env={"PATH": os.defpath}, cwd="/", check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise QueryFailed("it did not finish in time. Use a simpler query.") from None
    if child.returncode == 0:
        return child.stdout.decode("utf-8", "replace")
    if child.returncode == 3:
        raise QueryFailed(child.stderr.decode("utf-8", "replace")[:300])
    raise QueryFailed("it failed. Its result is too large, or it needs too much memory or time, or "
                      "a value in it cannot be printed. Use a simpler query.")


def _shown(output: OciOutput, stdout: str) -> str:
    """The CLI's JSON result without secret values, then shaped by the command's --query.

    Raises ValueError for a result that should be JSON and is not: it cannot be
    searched for secrets, so it is not shown.
    """
    if output.text or not stdout.strip():
        return stdout
    # Parsed, the JSON takes several times its size in this process, the server.
    if len(stdout) > MAX_INPUT_CHARS:
        raise _TooLarge()
    data = redact(json.loads(stdout), output.service)
    if output.query:
        return _query(output.query, output.raw, data)
    # As the CLI prints it: `café-web`, not `caf\u00e9-web`, so a filter can match it.
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _success(output: OciOutput, stdout: str, stderr: str) -> tuple:
    """The result of a command that exited 0, or the failure Aurora makes of it."""
    try:
        shown = _shown(output, stdout)
        filtered = apply(output.filters, shown) if output.filters else shown
    except _TooLarge:
        return 1, "", _TOO_LARGE
    except QueryFailed as refused:
        return 1, "", "Aurora could not apply --query: %s" % refused
    except FilterError as refused:
        return 1, "", "Aurora could not apply the output filter: %s" % refused
    except (ValueError, RecursionError):
        return 1, "", ("The command succeeded, but its output was not JSON. Aurora could "
                       "not check it for secrets, so it is not shown.")
    if filtered.strip():  # `wc -l` and `grep -c` answer 0 for no output
        return 0, filtered, stderr
    return 0, NO_MATCHES if stdout.strip() else NO_RESULTS, stderr


def finish_oci_result(output: OciOutput, returncode: int, stdout: str, stderr: str) -> tuple:
    """``(returncode, stdout, stderr)`` as the agent should see them.

    A success loses its secret values, then has the query and the filters
    applied, and says so when nothing is left: the CLI prints nothing at all
    for an empty list. A failure the agent should not retry gets advice in
    front of the CLI's own error.
    """
    stdout, stderr = stdout or "", stderr or ""
    if returncode == 0:
        return _success(output, stdout, stderr)
    # terminal_run reports a timeout as exit 124.
    hint = _TIMEOUT if returncode == 124 else next(
        (advice for marker, advice in _HINTS if marker in stderr or marker in stdout), None)
    # The CLI reports a failure on stderr. Whatever it had printed by then was
    # not checked for secrets, so only a text result is passed on.
    stderr = _CLI_TIPS.sub("", stderr)
    return (returncode, stdout if output.text else "",
            "%s\n\nOriginal error:\n%s" % (hint, stderr.strip()) if hint else stderr)
