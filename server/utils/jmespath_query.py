"""A JMESPath query, run in a child process with a memory, CPU and output limit.

A short query can ask for a result of any size (`data|[@,@]|[@,@]|...` doubles
at every step), and the process that asks is the server, so the query never
runs in it. The child gets the data on stdin, no environment but PATH, and
Python's isolated mode: no PYTHON* variable, no user site, no current directory.

Used for the `--query` Aurora applies itself to Oracle Cloud results
(connectors/oci_connector/exec_env.py) and for the path of a monitor's tool check.
"""

import json
import os
import subprocess
import sys

import jmespath

# The child process that runs a query: this text is its program.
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
    """The query could not be applied. Its text is for the agent."""


def search(expression: str, raw: bool, data) -> str:
    """What the JMESPath *expression* selects from *data*, printed as the AWS and OCI CLIs print it.

    A string result is printed bare when *raw*, anything else as JSON. Nothing
    selected prints nothing. Raises QueryFailed.
    """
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
