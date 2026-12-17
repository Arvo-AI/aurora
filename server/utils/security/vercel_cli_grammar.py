"""What Aurora runs with the Vercel CLI: a fixed set of reads, in every mode.

The access token a user saves for investigations is whatever they created in
Vercel, and Vercel has no read-only token. So the limit is here: a command is
run only when its subcommand, every option and the number of positional
arguments are on the list below, and the subcommand comes first: the CLI
deploys the current directory when its first argument is an option
(``vercel --json logs`` deploys a directory named ``logs``). Anything not listed is refused, which covers
a subcommand or option a later CLI version adds.

That keeps out the commands that change Vercel (``deploy``, ``env``,
``alerts mute``), the ones that return secrets (``env pull``), the generic
``api`` command, and the options that would send the token somewhere else or
read another configuration (``--token``, ``--cwd``, ``--global-config``,
``--local-config``).
"""

from __future__ import annotations

import re
from typing import Dict, List, NamedTuple, Optional, Tuple

EXECUTABLES = ("vercel", "vc")

# Option name -> whether it takes a value.
Options = Dict[str, bool]

_GLOBAL: Options = {
    "--scope": True, "-S": True,
    "--no-color": False, "--non-interactive": False, "--no-retry": False,
}
_PROJECT: Options = {"--project": True, "-p": True, "--json": False}
_WINDOW: Options = {"--since": True, "-s": True, "--until": True, "-u": True}
_PAGE: Options = {"--limit": True, "-n": True, "--next": True}
_ENVIRONMENT: Options = {"--environment": True, "-e": True}
_ALL: Options = {"--all": False, "-a": False}


class _Read(NamedTuple):
    options: Options
    # How many positional arguments it takes, and which values when only some are allowed.
    positionals: Tuple[int, int]
    choices: Optional[Tuple[str, ...]] = None


# `list` names its project as the argument and has no --project.
_LIST = _Read({"--json": False, **_PAGE, **_ENVIRONMENT, **_ALL,
               "--meta": True, "--policy": True, "--status": True,
               # Not in the help of 69.4.0, and still accepted: production deployments only.
               "--prod": False}, (0, 1))

_READS: Dict[Tuple[str, ...], _Read] = {
    ("logs",): _Read(
        {**_PROJECT, **_WINDOW, **_PAGE, **_ENVIRONMENT, **_ALL,
         "--deployment": True, "--query": True, "-q": True},
        (0, 1), ("runtime", "requests", "function-invocations"),
    ),
    ("metrics",): _Read(
        {**_PROJECT, **_WINDOW, **_ENVIRONMENT, "--all": False, "--limit": True, "-n": True,
         "--aggregation": True, "--bucket-timezone": True, "--granularity": True,
         "--group-by": True, "--order": True, "--order-by": True, "--query": True, "-q": True},
        (0, 1),
    ),
    ("metrics", "schema"): _Read(_PROJECT, (0, 1)),
    ("list",): _LIST,
    ("ls",): _LIST,
    ("inspect",): _Read({"--json": False, "--logs": False}, (1, 1)),
    ("alerts",): _Read({**_PROJECT, **_WINDOW, **_PAGE, **_ALL, "--type": True, "--view": True, "--ai": False}, (0, 0)),
    ("alerts", "inspect"): _Read({**_PROJECT, **_ALL}, (1, 1)),
}

ALLOWED = "logs, metrics, list, inspect, alerts and alerts inspect"


def _split_option(token: str) -> Tuple[str, Optional[str]]:
    if token.startswith("--") and "=" in token:
        name, value = token.split("=", 1)
        return name, value
    return token, None


def rejection(tokens: List[str]) -> str:
    """Why the Vercel command in *tokens* is not run, or '' when it is one of the reads.

    *tokens* is the command as an argument list, starting with ``vercel``.
    """
    if not tokens or tokens[0] not in EXECUTABLES:
        return "it is not a vercel command"
    arguments = tokens[1:]
    if not arguments:
        return "it names no Vercel command; Aurora runs only %s" % ALLOWED
    if arguments[0].startswith("-"):
        # The CLI takes an option in first place to mean `deploy`.
        return "the Vercel command must come first, before any option ('%s')" % arguments[0]
    unknown = _unknown_command(arguments[:1])
    if unknown:
        return unknown
    # A two-word read has its second word directly after the first.
    path = tuple(arguments[:2]) if tuple(arguments[:2]) in _READS else tuple(arguments[:1])
    options, words, reason = _parse(arguments[len(path):])
    if reason:
        return reason
    words = list(path) + words
    read = _READS[path]
    for name in options:
        if name not in read.options and name not in _GLOBAL:
            return "option '%s' is not accepted by 'vercel %s' here" % (name, " ".join(path))
    return _operands_rejection(path, read, words[len(path):])


def _parse(arguments: List[str]) -> Tuple[List[str], List[str], str]:
    """Option names and plain words of *arguments*, or the reason they cannot be told apart."""
    options: List[str] = []
    words: List[str] = []
    rest = iter(arguments)
    for token in rest:
        if not token.startswith("-") or token == "-":
            words.append(token)
            continue
        name, value = _split_option(token)
        options.append(name)
        takes_value = _known_value(name)
        if takes_value is None:
            # An option this module does not know may or may not take a value,
            # so the words after it cannot be told apart.
            return options, words, "option '%s' is not one Aurora passes to the Vercel CLI" % name
        reason = ""
        if takes_value and value is None:
            reason = _separate_value_rejection(name, next(rest, None))
        elif takes_value and value == "":
            # `--scope=` would count as naming a team and name none.
            reason = "option '%s' needs a value" % name
        elif not takes_value and value is not None:
            reason = "option '%s' takes no value" % name
        if reason:
            return options, words, reason
    return options, words, ""


def _separate_value_rejection(name: str, value: Optional[str]) -> str:
    """Why *value*, written as its own word after option *name*, is not taken."""
    if value is None:
        return "option '%s' needs a value" % name
    if not value.startswith("-"):
        return ""
    # The CLI would read it as another option (`--meta -d` turns debug on).
    if name.startswith("--"):
        return "the value of '%s' starts with '-'; write it as %s=<value>" % (name, name)
    return "the value of '%s' starts with '-'" % name


# `inspect` and `list` put their argument into the request path as written, so
# '../' or '?' in it would ask the API for something else.
_NAMED_IN_URL = ("inspect", "list", "ls")
_NAME_RE = re.compile(r"(https?://)?[A-Za-z0-9][A-Za-z0-9._-]*(:\d+)?/?")


def _operands_rejection(path: Tuple[str, ...], read: _Read, operands: List[str]) -> str:
    low, high = read.positionals
    if not low <= len(operands) <= high:
        if path == ("alerts",):
            return "'alerts %s' is not a read; Aurora only lists and inspects alerts" % operands[0]
        return "'vercel %s' takes %s here, not %d" % (" ".join(path), _count(low, high), len(operands))
    if read.choices and operands and operands[0] not in read.choices:
        return "'%s' is not a log source; use one of %s" % (operands[0], ", ".join(read.choices))
    if path[0] in _NAMED_IN_URL:
        for operand in operands:
            if not _NAME_RE.fullmatch(operand):
                return "'%s' is not a project name, deployment ID or deployment URL" % operand
    return ""


def _unknown_command(words: List[str]) -> str:
    if not words or (words[0],) in _READS:
        return ""
    return "'%s' is not a Vercel command Aurora runs; it runs only %s" % (words[0], ALLOWED)


def _known_value(name: str) -> Optional[bool]:
    """Whether option *name* takes a value, or None when no read accepts it."""
    if name in _GLOBAL:
        return _GLOBAL[name]
    for read in _READS.values():
        if name in read.options:
            return read.options[name]
    return None


def _count(low: int, high: int) -> str:
    if low == high:
        return "one argument" if low == 1 else "%d arguments" % low
    return "at most one argument" if high == 1 else "%d to %d arguments" % (low, high)


def has_scope(tokens: List[str]) -> bool:
    """Whether a command this module accepted names its team itself. A value
    written apart from its option cannot start with '-', so no value is
    mistaken for the option."""
    return any(_split_option(t)[0] in ("--scope", "-S") for t in tokens)
