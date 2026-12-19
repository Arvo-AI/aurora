"""Text filters for kubectl output, applied by Aurora itself.

A command for a connected cluster reaches kubectl with no shell: over the
Aurora agent on the cluster, or as a subprocess with the cluster's kubeconfig
(utils/internal/api_handler.py). So `logs ... | grep -c failed` used to arrive
at kubectl as arguments and fail, and neither an investigation nor a monitor
could narrow a busy log to the lines that matter.

Now the part before the first pipe goes to kubectl, and the filters after it
are applied here, in Python, to what kubectl printed. No program runs for them,
anywhere. Only the filters and options below are accepted, a pattern is matched
with a time limit, and anything else is refused with a sentence that says what
is supported.
"""

import shlex
import time
from decimal import Decimal
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import regex

FILTERS = ("grep", "egrep", "fgrep", "wc", "head", "tail", "sort", "uniq")
SUPPORTED_WORDS = "grep, wc, head, tail, sort and uniq"

# A larger output should be narrowed by kubectl first (--since, --tail, -l).
MAX_INPUT_CHARS = 30_000_000
# The whole filter step, so one pattern that backtracks badly cannot hold a worker.
TIME_BUDGET_SECONDS = 10.0
MAX_PATTERN_CHARS = 1000
# A count such as `{500}` is compiled by repetition and nested counts multiply,
# so `((a{999}){999}){999}` is twenty characters and gigabytes to compile, with
# no time limit to stop it. _compile_cost bounds that work and it is held to this.
MAX_COMPILE_COST = 1_000_000
_COUNT = regex.compile(r"(\)?)\{(\d*),?(\d*)\}")
# Under the verbose flag a count may hold spaces and comments, which _COUNT does not
# read. Every way of turning it on has this shape: `(?x)`, `(?ix:`, `(?x-i)`.
_VERBOSE_FLAG = regex.compile(r"\(\?[A-Za-z0-9]*x[A-Za-z0-9]*(?:-[A-Za-z0-9]*)?[):]")

# Outside quotes these mean something to a shell, and no shell runs here.
_NEVER = {";": "';'", "&": "'&'", "<": "'<'", ">": "'>'", "`": "a backtick", "\n": "a new line",
          "\r": "a new line"}


class FilterError(ValueError):
    """The command cannot be run this way. The message is shown to whoever wrote it."""


@dataclass
class Filter:
    program: str
    # grep
    patterns: List[str] = field(default_factory=list)
    count: bool = False
    invert: bool = False
    ignore_case: bool = False
    fixed: bool = False
    extended: bool = False
    word: bool = False
    line: bool = False
    # wc
    wc_fields: str = ""
    # head / tail
    lines: int = 10
    from_line: bool = False
    # sort
    reverse: bool = False
    numeric: bool = False
    unique: bool = False
    # uniq
    uniq_count: bool = False
    only_repeated: bool = False
    only_single: bool = False
    compiled: Optional[object] = None


def _split(command: str) -> List[str]:
    """*command* cut at every pipe outside quotes. Refuses what only a shell would read."""
    parts: List[str] = []
    buf: List[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < len(command):
                buf.append(command[i + 1])
                i += 1
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == "\\" and i + 1 < len(command):
            buf.append(ch)
            buf.append(command[i + 1])
            i += 1
        elif ch == "|":
            if command[i + 1:i + 2] == "|":
                raise FilterError("'||' is not supported: no shell runs this command")
            parts.append("".join(buf).strip())
            buf = []
        elif ch in _NEVER:
            raise FilterError("%s is not supported: no shell runs this command. Pipe into %s only"
                              % (_NEVER[ch], SUPPORTED_WORDS))
        elif ch == "$" and command[i + 1:i + 2] == "(":
            raise FilterError("'$(' is not supported: no shell runs this command")
        else:
            buf.append(ch)
        i += 1
    if quote:
        raise FilterError("the command has an unbalanced quote")
    parts.append("".join(buf).strip())
    return parts


def _number(value: str, what: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise FilterError("%s needs a number, got %r" % (what, value)) from None
    if number < 0:
        raise FilterError("%s needs a number of 0 or more" % what)
    return number


_GREP_FLAGS = {"c": "count", "v": "invert", "i": "ignore_case", "F": "fixed", "E": "extended",
               "w": "word", "x": "line"}
_GREP_LONG = {"--count": "count", "--invert-match": "invert", "--ignore-case": "ignore_case",
              "--fixed-strings": "fixed", "--extended-regexp": "extended", "--word-regexp": "word",
              "--line-regexp": "line"}


def _parse_grep(argv: List[str]) -> Filter:
    f = Filter(program="grep", extended=argv[0] == "egrep", fixed=argv[0] == "fgrep")
    words: List[str] = []
    i, options = 1, True
    while i < len(argv):
        token = argv[i]
        if options and token == "--":
            options = False
        elif options and token.startswith("--"):
            name, separator, value = token.partition("=")
            if name in _GREP_LONG:
                setattr(f, _GREP_LONG[name], True)
            elif name == "--regexp":
                # '--regexp=' gives an empty pattern; only a bare '--regexp' takes the next word.
                if not separator:
                    i += 1
                    if i >= len(argv):
                        raise FilterError("grep --regexp needs a pattern")
                    value = argv[i]
                f.patterns.append(value)
            else:
                raise FilterError("grep option %s is not supported (use -c -v -i -E -F -w -x -e)" % name)
        elif options and token.startswith("-") and len(token) > 1:
            j = 1
            while j < len(token):
                letter = token[j]
                if letter == "e":
                    rest = token[j + 1:]
                    if not rest:
                        i += 1
                        if i >= len(argv):
                            raise FilterError("grep -e needs a pattern")
                        rest = argv[i]
                    f.patterns.append(rest)
                    break
                if letter not in _GREP_FLAGS:
                    raise FilterError("grep option -%s is not supported (use -c -v -i -E -F -w -x -e)" % letter)
                setattr(f, _GREP_FLAGS[letter], True)
                j += 1
        else:
            words.append(token)
        i += 1
    if not f.patterns:
        if not words:
            raise FilterError("grep needs a pattern")
        f.patterns.append(words.pop(0))
    if words:
        raise FilterError("grep reads the command's output: it takes no file names (%s)" % " ".join(words))
    if sum(len(p) for p in f.patterns) > MAX_PATTERN_CHARS:
        raise FilterError("the grep pattern is longer than %d characters" % MAX_PATTERN_CHARS)
    f.compiled = _compile(f)
    return f


_POSIX_CLASSES = {
    "[:digit:]": r"0-9", "[:alpha:]": r"a-zA-Z", "[:alnum:]": r"a-zA-Z0-9", "[:upper:]": r"A-Z",
    "[:lower:]": r"a-z", "[:space:]": r"\s", "[:blank:]": r" \t", "[:punct:]": r"!-/:-@\[-`{-~",
    "[:xdigit:]": r"0-9A-Fa-f",
}


def _basic_to_extended(pattern: str) -> str:
    """grep's default (basic) syntax, where \\| \\( \\) \\{ \\} \\+ \\? are the special ones."""
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            nxt = pattern[i + 1]
            out.append(nxt if nxt in "|(){}+?" else ch + nxt)
            i += 2
            continue
        out.append("\\" + ch if ch in "|(){}+?" else ch)
        i += 1
    return "".join(out)


def _to_python(f: Filter, pattern: str) -> str:
    if f.fixed:
        return regex.escape(pattern)
    if not f.extended:
        pattern = _basic_to_extended(pattern)
    for posix, python in _POSIX_CLASSES.items():
        pattern = pattern.replace(posix, python)
    return pattern


def _compile_cost(body: str) -> int:
    """An upper bound on the work of compiling *body*.

    Only a count on a group can multiply what is inside it, so those multiply
    together. Counts on single items add up: an IPv6 address is eight `{4}`.
    """
    if _VERBOSE_FLAG.search(body):
        raise FilterError("the grep pattern cannot use the (?x) flag")
    items, groups = 1, 1
    for group, low, high in _COUNT.findall(body):
        count = max(1, int(low or 0), int(high or 0))
        if group:
            groups *= count
        else:
            items += count
    return len(body) * items * groups


def _compile(f: Filter):
    parts = [_to_python(f, p) for p in f.patterns]
    body = "|".join("(?:%s)" % p for p in parts)
    if f.word:
        body = r"(?<![\w])(?:%s)(?![\w])" % body
    if f.line:
        body = r"^(?:%s)$" % body
    if not f.fixed and _compile_cost(body) > MAX_COMPILE_COST:
        raise FilterError("the grep pattern repeats too much: use smaller {n} counts")
    try:
        return regex.compile(body, regex.IGNORECASE if f.ignore_case else 0)
    except regex.error as bad:
        raise FilterError("the grep pattern is not valid: %s" % bad) from None


def _parse_wc(argv: List[str]) -> Filter:
    f = Filter(program="wc")
    for token in argv[1:]:
        if token in ("--lines", "--words", "--chars", "--bytes"):
            f.wc_fields += {"--lines": "l", "--words": "w", "--chars": "m", "--bytes": "c"}[token]
        elif token.startswith("-") and len(token) > 1 and all(c in "lwcm" for c in token[1:]):
            f.wc_fields += token[1:]
        else:
            raise FilterError("wc %s is not supported (use -l, -w or -c)" % token)
    return f


def _parse_head_tail(argv: List[str]) -> Filter:
    f = Filter(program=argv[0])
    i = 1
    while i < len(argv):
        token = argv[i]
        if token in ("-n", "--lines"):
            i += 1
            if i >= len(argv):
                raise FilterError("%s -n needs a number" % f.program)
            value = argv[i]
        elif token.startswith("--lines="):
            value = token.split("=", 1)[1]
        elif token.startswith("-n"):
            value = token[2:]
        elif token.startswith("-") and token[1:].isdigit():
            value = token[1:]
        else:
            raise FilterError("%s %s is not supported (use -n N)" % (f.program, token))
        has_plus = value.startswith("+")
        if has_plus:
            value = value[1:]
        # Each count decides on its own whether it is '+N', so a later '-n 2' undoes '-n +3'.
        f.from_line = f.program == "tail" and has_plus
        f.lines = _number(value, "%s -n" % f.program)
        i += 1
    return f


def _parse_sort(argv: List[str]) -> Filter:
    f = Filter(program="sort")
    for token in argv[1:]:
        if token.startswith("-") and len(token) > 1 and all(c in "rnu" for c in token[1:]):
            f.reverse |= "r" in token
            f.numeric |= "n" in token
            f.unique |= "u" in token
        else:
            raise FilterError("sort %s is not supported (use -r, -n or -u)" % token)
    return f


def _parse_uniq(argv: List[str]) -> Filter:
    f = Filter(program="uniq")
    for token in argv[1:]:
        if token.startswith("-") and len(token) > 1 and all(c in "cdu" for c in token[1:]):
            f.uniq_count |= "c" in token
            f.only_repeated |= "d" in token
            f.only_single |= "u" in token
        else:
            raise FilterError("uniq %s is not supported (use -c, -d or -u)" % token)
    return f


_PARSERS = {"grep": _parse_grep, "egrep": _parse_grep, "fgrep": _parse_grep, "wc": _parse_wc,
            "head": _parse_head_tail, "tail": _parse_head_tail, "sort": _parse_sort, "uniq": _parse_uniq}


def parse(command: str) -> Tuple[str, List[Filter]]:
    """(what kubectl runs, the filters Aurora applies to its output). Raises FilterError.

    A command with no pipe comes back as it was, with no filters.
    """
    segments = _split(command)
    head, rest = segments[0], segments[1:]
    if not head:
        raise FilterError("the command is empty before the pipe")
    filters = []
    for segment in rest:
        try:
            argv = shlex.split(segment)
        except ValueError:
            raise FilterError("a filter after the pipe could not be read: %s" % segment) from None
        if not argv:
            raise FilterError("a pipe has nothing after it")
        if argv[0] not in _PARSERS:
            raise FilterError("after a pipe only %s are supported, and Aurora applies them itself; "
                              "%r is not one of them" % (SUPPORTED_WORDS, argv[0]))
        filters.append(_PARSERS[argv[0]](argv))
    return head, filters


def _lines(text: str) -> List[str]:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _numeric_key(line: str) -> Decimal:
    """The leading number as an exact value: a float would make 2**53 and 2**53+1 equal."""
    match = regex.match(r"\s*(-?\d+(?:\.\d+)?)", line)
    return Decimal(match.group(1)) if match else Decimal(0)


def _apply_one(f: Filter, lines: List[str], deadline: float, final_newline: bool = True) -> List[str]:
    if f.program == "grep":
        kept = []
        for line in lines:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FilterError("the grep pattern took longer than %d seconds" % TIME_BUDGET_SECONDS)
            try:
                hit = f.compiled.search(line, timeout=remaining) is not None
            except TimeoutError:
                raise FilterError("the grep pattern took longer than %d seconds" % TIME_BUDGET_SECONDS) from None
            if hit != f.invert:
                kept.append(line)
        return [str(len(kept))] if f.count else kept
    if f.program == "wc":
        text = "\n".join(lines)
        ends = 1 if lines and final_newline else 0
        counts = {"l": len(lines) - (1 if lines and not final_newline else 0), "w": len(text.split()),
                  "m": len(text) + ends, "c": len(text.encode("utf-8")) + ends}
        fields = f.wc_fields or "lwc"
        return [" ".join(str(counts[c]) for c in dict.fromkeys(fields))]
    if f.program == "head":
        return lines[:f.lines]
    if f.program == "tail":
        if f.from_line:
            return lines[max(f.lines - 1, 0):]
        return lines[-f.lines:] if f.lines else []
    if f.program == "sort":
        ordered = sorted(lines, key=_numeric_key if f.numeric else None, reverse=f.reverse)
        return list(dict.fromkeys(ordered)) if f.unique else ordered
    if f.program == "uniq":
        runs: List[Tuple[str, int]] = []
        for line in lines:
            if runs and runs[-1][0] == line:
                runs[-1] = (line, runs[-1][1] + 1)
            else:
                runs.append((line, 1))
        if f.only_repeated:
            runs = [r for r in runs if r[1] > 1]
        if f.only_single:
            runs = [r for r in runs if r[1] == 1]
        return ["%7d %s" % (n, line) if f.uniq_count else line for line, n in runs]
    raise FilterError("unknown filter %s" % f.program)


def _final_newline_after(f: Filter, before: List[str], after: List[str], final_newline: bool) -> bool:
    """Whether the output ends with a newline. Only head and tail can pass on a last line that had none."""
    if final_newline or not after:
        return True
    if f.program == "head":
        return len(after) != len(before)
    return f.program != "tail"


def apply(filters: List[Filter], output: str) -> str:
    """Run *filters* over what kubectl printed, in order. Raises FilterError."""
    if not filters:
        return output
    if len(output) > MAX_INPUT_CHARS:
        raise FilterError("the output is larger than %d MB; narrow the command first (a time range, a limit, a selector)"
                          % (MAX_INPUT_CHARS // 1_000_000))
    deadline = time.monotonic() + TIME_BUDGET_SECONDS
    lines = _lines(output)
    # `wc -l` counts newline characters, so it must know whether the last line had one.
    final_newline = output == "" or output.endswith("\n")
    for f in filters:
        result = _apply_one(f, lines, deadline, final_newline)
        final_newline = _final_newline_after(f, lines, result, final_newline)
        lines = result
    return "\n".join(lines)
