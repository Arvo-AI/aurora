"""What Aurora asks a laptop to read from a tool's own web API.

Some tools have no command-line program on a laptop, only a token: Datadog,
Sentry, Splunk. For those the laptop makes the request itself, with the login
it finds there, and returns the answer. Aurora never sees the login.

A request is written ``api NAME METHOD PATH [--data JSON]``. It names a tool and
a path, never a full address, and only the requests listed for the tool in
apis.json are sent. The laptop holds the same list and the same rules
(cli/src/apirules.js) and decides again for itself; both run the cases in
cli/test/vectors.json. apis.json here is a copy of cli/src/apis.json that a
test keeps identical.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List

PROGRAM = "api"

_SPEC = json.loads(Path(__file__).with_name("apis.json").read_text(encoding="utf-8"))
APIS: Dict[str, Dict[str, Any]] = _SPEC["apis"]

_MAX_PATH = 4096
_MAX_BODY = 8000
_MAX_SEARCH = 8000

# Splunk search commands that only read. A search may write (outputlookup,
# collect), send (sendemail), delete, or run another search by name
# (savedsearch, map, macros), so a command that is not on this list is refused,
# whatever it is.
SPL_READS = frozenset({
    "search", "where", "stats", "eval", "table", "fields", "head", "tail", "sort", "dedup", "rex",
    "regex", "timechart", "chart", "top", "rare", "rename", "bin", "bucket", "spath", "tstats",
    "metadata", "eventcount", "lookup", "inputlookup", "join", "append", "appendcols", "appendpipe",
    "transaction", "fillnull", "filldown", "mvexpand", "mvcombine", "makemv", "nomv", "convert",
    "eventstats", "streamstats", "addtotals", "addcoltotals", "datamodel", "union", "multisearch",
    "foreach", "xyseries", "untable", "iplocation", "addinfo", "reverse", "uniq", "format", "return",
    "mstats", "mcatalog", "fieldsummary", "replace", "strcat", "rangemap", "accum", "delta",
    "makeresults",
})

_SPL_COMMAND = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PLAIN_PATH = re.compile(r"[\x21-\x7e]+")
_ESCAPE = re.compile(r"%.{0,2}")
_HEX_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")
_ONE_PART = re.compile(r"\{[a-z_]+\}")
_MANY_PARTS = re.compile(r"\{[a-z_]+\*\}")
_GRAPHQL_WRITE = re.compile(r"\b(mutation|subscription)\b", re.IGNORECASE | re.ASCII)
_TIME = re.compile(r"[\w@:.+-]{1,64}", re.ASCII)
_SPL_KEYS = ("search", "earliest_time", "latest_time", "count")


def _refuse_constant(_name: str):
    raise ValueError("not JSON")


def spl_rejection(search: Any) -> str:
    """Why *search* is not a reading Splunk search, or ''.

    Every command is checked: the first word, and the word after each pipe and
    each opening bracket (a subsearch), outside quotes.
    """
    if not isinstance(search, str) or not search.strip():
        return "a search is needed"
    if len(search) > _MAX_SEARCH:
        return "the search is too long"
    if "`" in search:
        return "macros are refused: write the search out"
    quoted = False
    expecting = True
    i = 0
    while i < len(search):
        c = search[i]
        if quoted:
            if c == "\\":
                i += 1
            elif c == '"':
                quoted = False
        elif c in "|[":
            expecting = True
        elif not expecting:
            if c == '"':
                quoted = True
        elif c not in " \t\n\r":
            word = _SPL_COMMAND.match(search, i)
            if not word:
                return "the search could not be read: start it, and each part after a |, with a command"
            command = word.group(0).lower()
            if command not in SPL_READS:
                return "'%s' is not a reading search command a laptop runs" % command[:24]
            i = word.end() - 1
            expecting = False
        i += 1
    return "the search ends where a command should be" if expecting else ""


def _path_rejection(path: Any, api: Dict[str, Any]) -> str:
    """A path is plain: printable, no way out of where it starts, no escape that hides one."""
    if not isinstance(path, str) or not path.startswith("/"):
        return "the path starts with /: it is a path, not a full address"
    if len(path) > _MAX_PATH:
        return "the path is too long"
    if not _PLAIN_PATH.fullmatch(path):
        return "the path has a space or a character that is not plain text: encode it"
    if "#" in path or "\\" in path:
        return "the path may not contain # or a backslash"
    plain = path.split("?", 1)[0]
    if ".." in plain or "//" in plain:
        return "the path may not contain .. or //"
    for escape in _ESCAPE.findall(plain):
        if not _HEX_ESCAPE.fullmatch(escape):
            return "the path has a broken % escape"
        code = int(escape[1:], 16)
        if code in (0x2E, 0x5C, 0x25, 0x7F) or code < 0x20:
            return "the path has an escape that hides a dot, a backslash or another escape"
        if code == 0x2F and not api.get("encoded_slash"):
            return "the path has an escaped slash"
    return ""


def _trimmed(path: str) -> str:
    return path[:-1] if len(path) > 1 and path.endswith("/") else path


def matches(pattern: str, plain: str) -> bool:
    """``{name}`` is one part of the path, ``{name*}`` is one or more."""
    want = _trimmed(pattern).split("/")[1:]
    have = _trimmed(plain).split("/")[1:]

    def walk(w: int, h: int) -> bool:
        if w == len(want):
            return h == len(have)
        part = want[w]
        if _MANY_PARTS.fullmatch(part):
            take = 1
            while h + take <= len(have):
                if all(have[h:h + take]) and walk(w + 1, h + take):
                    return True
                take += 1
            return False
        if h >= len(have) or not have[h]:
            return False
        if _ONE_PART.fullmatch(part):
            return walk(w + 1, h + 1)
        return part == have[h] and walk(w + 1, h + 1)

    return walk(0, 0)


def _is_time(value: Any) -> bool:
    """A time or a count: a short plain string, or a number."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return False
    return bool(_TIME.fullmatch(value if isinstance(value, str) else json.dumps(value)))


def _body_rejection(kind: str, data: Dict[str, Any]) -> str:
    if kind == "graphql-read":
        extra = [key for key in data if key not in ("query", "variables")]
        if extra:
            return 'a query takes "query" and "variables", not "%s"' % extra[0][:24]
        query = data.get("query")
        if not isinstance(query, str) or not query.strip():
            return 'the body needs a "query"'
        if _GRAPHQL_WRITE.search(query):
            return "only queries are sent: a mutation changes data"
        return ""
    if kind == "spl":
        extra = [key for key in data if key not in _SPL_KEYS]
        if extra:
            return 'a search takes %s, not "%s"' % (", ".join(_SPL_KEYS), extra[0][:24])
        for key in _SPL_KEYS[1:]:
            if key in data and not _is_time(data[key]):
                return '"%s" is not a time or a number' % key
        return spl_rejection(data.get("search"))
    return ""


def rejection(args: List[str]) -> str:
    """Why ``api <args>`` cannot be sent to a laptop, or ''."""
    if len(args) not in (3, 5):
        return "write it as: api NAME METHOD PATH, with --data JSON after it for a search"
    name, method, path = args[0], args[1], args[2]
    api = APIS.get(name)
    if api is None:
        return "'%s' is not a tool a laptop reads through its API (known: %s)" % (
            name[:24], ", ".join(APIS))
    if method not in ("GET", "POST"):
        return "the method is GET, or POST for a listed search"
    bad_path = _path_rejection(path, api)
    if bad_path:
        return bad_path
    plain = path.split("?", 1)[0]
    for pattern in api.get("deny") or []:
        if re.search(pattern, plain, re.IGNORECASE):
            return "that path holds credentials or security settings"
    rule = next((r for r in api["reads"] if r["method"] == method and matches(r["path"], plain)), None)
    if rule is None:
        return "%s %s is not a request a laptop makes to %s. It makes: %s" % (
            method, plain[:60], api["label"],
            "; ".join("%s %s" % (r["method"], r["path"]) for r in api["reads"]))
    if not rule.get("body"):
        return "" if len(args) == 3 else "this request takes no --data"
    if len(args) != 5 or args[3] != "--data":
        return "this request needs --data with a JSON body"
    if len(args[4]) > _MAX_BODY:
        return "the body is too long"
    try:
        data = json.loads(args[4], parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        return "the body after --data is not JSON"
    if not isinstance(data, dict):
        return "the body is a JSON object"
    return _body_rejection(rule["body"], data)


def requests_of(name: str) -> List[str]:
    """The requests a laptop makes to *name*, each with what it returns, for the agent."""
    api = APIS.get(name)
    if api is None:
        return []
    return [
        "%s %s%s: %s" % (r["method"], r["path"], " --data JSON" if r.get("body") else "", r["what"])
        for r in api["reads"]
    ]
