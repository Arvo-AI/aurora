"""Telling options from plain words on a command line, for the CLIs Aurora
runs only a fixed list of reads with (``vercel_cli_grammar``,
``railway_cli_grammar``).

Only spellings that cannot be read two ways are taken: an option is a known
name written whole, with its value as the next word or after ``=``. A cluster
of short options (``-db``), a value glued to a short option (``-sapi``) and an
option no read accepts are each refused, since the words after them could not
be told apart.
"""

from __future__ import annotations

from typing import Callable, List, Optional, Tuple


def split_option(token: str) -> Tuple[str, Optional[str]]:
    if token.startswith("--") and "=" in token:
        name, value = token.split("=", 1)
        return name, value
    return token, None


def parse_options(
    arguments: List[str], known_value: Callable[[str], Optional[bool]], cli: str,
) -> Tuple[List[str], List[str], str]:
    """Option names and plain words of *arguments*, or the reason they cannot be told apart.

    *known_value* answers whether an option takes a value, or None when it is
    not an option the caller knows; *cli* names the CLI in the reason.
    """
    options: List[str] = []
    words: List[str] = []
    rest = iter(arguments)
    for token in rest:
        if not token.startswith("-") or token == "-":
            words.append(token)
            continue
        name, value = split_option(token)
        options.append(name)
        takes_value = known_value(name)
        if takes_value is None:
            # An option the caller does not know may or may not take a value,
            # so the words after it cannot be told apart.
            return options, words, "option '%s' is not one Aurora passes to the %s CLI" % (name, cli)
        reason = ""
        if takes_value and value is None:
            reason = _separate_value_rejection(name, next(rest, None))
        elif takes_value and value == "":
            # `--scope=` would count as naming a value and name none.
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
    # The CLI would read it as another option.
    if name.startswith("--"):
        return "the value of '%s' starts with '-'; write it as %s=<value>" % (name, name)
    return "the value of '%s' starts with '-'" % name
