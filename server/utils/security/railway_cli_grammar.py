"""What Aurora runs with the Railway CLI: a fixed set of reads, in every mode.

The token a user saves for investigations is whatever they created in Railway,
and Railway has no read-only token: a project token can deploy, and an account
or workspace token can do anything its owner can. So the limit is here. A
command is run only when its command words come first and are on the list
below, and every option and the number of arguments are on the list too.
Anything not listed is refused, which covers a command or option a later CLI
version adds.

That keeps out the commands that change Railway (``up``, ``redeploy``,
``down``, ``variable set``, ``scale``), the ones that return secrets
(``variable``, ``run``, ``shell``, ``connect``, ``ssh``), the ones that write
local state (``link``, ``login``), the generic ``api`` command, which sends any
GraphQL document, mutations included, and the live dashboard (``metrics
--watch``), which never returns.
"""

from __future__ import annotations

import re
from typing import Dict, List, NamedTuple, Optional, Tuple

from utils.security.cli_options import parse_options, split_option

EXECUTABLES = ("railway",)

# Option name -> whether it takes a value.
Options = Dict[str, bool]

_JSON: Options = {"--json": False}
_ENVIRONMENT: Options = {"--environment": True, "-e": True}
_PROJECT: Options = {"--project": True, "-p": True, **_ENVIRONMENT}
_SERVICE: Options = {"--service": True, "-s": True, **_PROJECT}
_WINDOW: Options = {"--since": True, "-S": True, "--until": True, "-U": True}


class _Read(NamedTuple):
    options: Options
    # Whether it takes one argument: only `logs` does, a deployment ID.
    takes_deployment: bool = False


_DEPLOYMENTS = _Read({**_SERVICE, **_JSON, "--limit": True})

_READS: Dict[Tuple[str, ...], _Read] = {
    ("logs",): _Read(
        {**_SERVICE, **_JSON, **_WINDOW,
         "--deployment": False, "-d": False, "--build": False, "-b": False,
         "--http": False, "--network": False, "--dns": False, "--latest": False,
         "--lines": True, "-n": True, "--tail": True, "--filter": True, "-f": True,
         # HTTP request logs.
         "--method": True, "--status": True, "--path": True, "--request-id": True,
         # Network flow logs.
         "--protocol": True, "--direction": True, "--peer": True, "--peer-kind": True,
         "--dropped": True, "--port": True, "--src": True, "--dst": True, "--host": True,
         "--drop-cause": True,
         # DNS query logs.
         "--domain": True, "--qname": True, "--qtype": True, "--rcode": True, "--zone": True},
        takes_deployment=True,
    ),
    ("metrics",): _Read(
        {**_SERVICE, **_JSON, **_WINDOW, "--all": False, "-a": False, "--raw": False,
         "--cpu": False, "--memory": False, "--network": False, "--volume": False,
         "--http": False, "--method": True, "--path": True},
    ),
    ("status",): _Read({**_PROJECT, **_JSON}),
    ("list",): _Read(_JSON),
    ("deployment", "list"): _DEPLOYMENTS,
    ("deployments", "list"): _DEPLOYMENTS,
    ("service", "list"): _Read({**_PROJECT, **_JSON}),
    ("service", "status"): _Read({**_SERVICE, **_JSON}),
}

ALLOWED = "logs, metrics, status, list, deployment list, service list and service status"

# How many lines or deployments one call may ask for: the CLI passes any number on.
_COUNTS = {"--lines": 5000, "-n": 5000, "--tail": 5000, "--limit": 1000}
_NAMES_PROJECT = ("--project", "-p")

# What the CLI sends as the deployment to read. Nothing else is an argument.
_DEPLOYMENT_ID_RE = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def rejection(tokens: List[str]) -> str:
    """Why the Railway command in *tokens* is not run, or '' when it is one of the reads.

    *tokens* is the command as an argument list, starting with ``railway``.
    """
    if not tokens or tokens[0] not in EXECUTABLES:
        return "it is not a railway command"
    arguments = tokens[1:]
    if not arguments:
        return "it names no Railway command; Aurora runs only %s" % ALLOWED
    if arguments[0].startswith("-"):
        return "the Railway command must come first, before any option ('%s')" % arguments[0]
    # The command words are the first one or two, with nothing between them:
    # `service` or `environment` followed by anything else links a directory.
    path = tuple(arguments[:2]) if tuple(arguments[:2]) in _READS else tuple(arguments[:1])
    if path not in _READS:
        return "'%s' is not a Railway command Aurora runs; it runs only %s" % (
            " ".join(arguments[:2]) if _is_group(arguments[0]) else arguments[0], ALLOWED)
    options, words, reason = parse_options(arguments[len(path):], _known_value, "Railway")
    if reason:
        return reason
    read = _READS[path]
    for name in options:
        if name not in read.options:
            return "option '%s' is not accepted by 'railway %s' here" % (name, " ".join(path))
    return _counts_rejection(arguments) or _arguments_rejection(path, read, words)


def _option_values(arguments: List[str]):
    """Each value-taking option of an accepted command, with its value. A value
    written apart cannot start with '-', so none is mistaken for an option."""
    for index, token in enumerate(arguments):
        name, value = split_option(token)
        if _known_value(name):
            yield name, value if value is not None else arguments[index + 1]


def _counts_rejection(arguments: List[str]) -> str:
    for name, value in _option_values(arguments):
        limit = _COUNTS.get(name)
        if limit and not (value.isascii() and value.isdigit() and 0 < int(value) <= limit):
            return "the value of '%s' must be a number from 1 to %d" % (name, limit)
    return ""


def needs_project(tokens: List[str]) -> bool:
    """Whether a command this module accepted reads one project and does not
    say which. Only `list` reads none. The CLI then needs the project a
    project token carries; with any other token it stops."""
    return tokens[1:2] != ["list"] and not any(name in _NAMES_PROJECT for name, _ in _option_values(tokens[1:]))


def _arguments_rejection(path: Tuple[str, ...], read: _Read, words: List[str]) -> str:
    if not words:
        return ""
    if not read.takes_deployment or len(words) > 1:
        return "'railway %s' takes %s here; name the service, environment and project with options" % (
            " ".join(path), "one deployment ID at most" if read.takes_deployment else "no argument")
    if not _DEPLOYMENT_ID_RE.fullmatch(words[0]):
        return "'%s' is not a deployment ID" % words[0]
    return ""


def _is_group(word: str) -> bool:
    return any(len(path) == 2 and path[0] == word for path in _READS)


def _known_value(name: str) -> Optional[bool]:
    """Whether option *name* takes a value, or None when no read accepts it."""
    for read in _READS.values():
        if name in read.options:
            return read.options[name]
    return None
