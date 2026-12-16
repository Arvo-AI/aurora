"""Hand chosen environment variables to a terminal pod over stdin.

`terminal_run` gives a pod command its environment by writing `export K='v'`
in front of it, and the whole string becomes the command of a Kubernetes exec:
part of the request URL, seen by the API server, its audit log and anything
that lists the pod's processes. That is tolerable for a token that expires
within the hour. It is not for a long-lived private key.

The variables named in STDIN_ONLY never travel that way, whoever the caller
is. They are sent on the exec's stdin instead, and a fixed wrapper reads them
into the environment before it starts the real command:

    NAME=<base64 of the value>      one line per variable
    <empty line>                    end of the variables

The wrapper is a constant and the command is its argument, so nothing secret
is interpolated into anything. The command itself runs with stdin closed.

This keeps a key out of requests, logs and process listings. It does not hide
it from another process of the same user in the same pod, which can read a
running command's environment from /proc: what the key may do is bounded by
the permissions its owner gave it, not by this channel.
"""

import base64
import re
from typing import Dict, List, Tuple

# Oracle Cloud's API signing key: the one credential here that does not expire.
STDIN_ONLY = frozenset({"OCI_CLI_KEY_CONTENT"})

_NAME = re.compile(r'^[A-Za-z_]\w*$', re.ASCII)

# Seconds the wrapper waits for each stdin line before giving up.
_READ_TIMEOUT = 30
# The exit code when the variables did not arrive intact. The command has not run.
CHANNEL_FAILED = 125

# $1 is the command, $2 its time limit in seconds.
#
# - The loop fails closed: a closed or silent stdin ends in CHANNEL_FAILED, never in
#   the command running without its credentials (the Oracle CLI, for one, would
#   then prompt to create a config file).
# - `printf x` keeps the newlines `$(...)` would strip from the end of a value.
# - base64 and export have their own stderr discarded: bash quotes the whole
#   `NAME=value` when it rejects a name, and that would print the value.
# - `timeout` enforces the limit inside the pod. The exec API cannot signal a
#   process, so without it a command outlives the request that gave up on it,
#   with the variables still in its environment.
WRAPPER = r'''set -u
fail() { echo "aurora-exec: $1" >&2; exit ''' + str(CHANNEL_FAILED) + r'''; }
while :; do
    IFS= read -r -t ''' + str(_READ_TIMEOUT) + r''' line || fail 'the credential channel closed before the command could start'
    [ -n "$line" ] || break
    value=$(printf '%s' "${line#*=}" | base64 -d 2>/dev/null && printf x) || fail 'a credential could not be decoded'
    export "${line%%=*}=${value%x}" 2>/dev/null || fail 'a credential has an invalid name'
done
unset line value
exec timeout --signal=TERM --kill-after=5 "$2" /bin/bash -c "$1" </dev/null
'''


def split_env(env: Dict[str, str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Split *env* into what may be written in the command and what goes over stdin."""
    return ({key: value for key, value in env.items() if key not in STDIN_ONLY},
            {key: value for key, value in env.items() if key in STDIN_ONLY})


def stdin_payload(secret_env: Dict[str, str]) -> str:
    """The text to write to the wrapper's stdin for *secret_env*."""
    lines = []
    for name, value in secret_env.items():
        if not _NAME.match(name):
            raise ValueError('not a valid environment variable name for the stdin channel')
        encoded = base64.b64encode(str(value).encode('utf-8')).decode('ascii')
        lines.append(f'{name}={encoded}\n')
    return ''.join(lines) + '\n'


def wrapped_argv(command: str, timeout: int) -> List[str]:
    """The exec argv that reads the stdin variables and then runs *command*.

    The in-pod limit is a little longer than *timeout* so that the caller's own
    timeout, with its clearer message, is the one that normally fires.
    """
    return ['/bin/bash', '-c', WRAPPER, 'aurora-exec', command, str(int(timeout) + 5)]
