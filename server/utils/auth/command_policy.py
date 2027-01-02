"""Org-level command policy engine (allowlist / denylist).

Evaluates every command before execution against org-configured regex rules.
Two independent lists, each independently togglable:

  1. Denylist (if enabled) - checked first. Match -> DENIED.
  2. Allowlist (if enabled) - checked second. Match -> ALLOWED, no match -> DENIED.
  3. Both off -> ALLOWED.

Compound shell expressions (;, &&, ||, |, subshells) are decomposed and each
atomic command is evaluated independently. One denied sub-command blocks the
entire expression.

Default for new orgs: both lists enabled, seeded with the Observability Only
template (read-only cloud/k8s/git/system commands allowed; universal deny
rules for dangerous patterns). Seeding happens at org creation time so every
org is protected from day one without any admin action.
Fail-open on DB error: if rules cannot be fetched, commands are allowed.
"""

import collections
import logging
import re
import shlex
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from utils.log_sanitizer import sanitize
from utils.security.oci_cli_grammar import READ_ACTION_LEADS, READ_ACTIONS

logger = logging.getLogger(__name__)

_SET_ORG = "SET myapp.current_org_id = %s"

# Each process has its own copy. A save clears only the API worker.
_CACHE_TTL = 30  # seconds
_CACHE_MAX = 512  # max orgs in cache before LRU eviction

_CacheEntry = Tuple[
    List["PolicyRule"],  # allow rules
    List["PolicyRule"],  # deny rules
    "ListStates",
    float,               # monotonic timestamp
]
_cache: "collections.OrderedDict[str, _CacheEntry]" = collections.OrderedDict()


@dataclass(frozen=True)
class CommandVerdict:
    allowed: bool
    rule_description: Optional[str] = None
    # Populated only when denylist blocked the command (id of the matched deny rule).
    deny_rule_id: Optional[int] = None
    # True when allowlist was enabled and no allow rule matched.
    allowlist_exhausted: bool = False
    # Set when a deny rule blocked a command an allow rule also matched.
    overlapped_allow: Optional[str] = None
    # Host compromise. An allow rule and a Yes click cannot lift it.
    platform_blocked: bool = False


@dataclass(frozen=True)
class PolicyRule:
    id: int
    mode: str
    pattern: str
    description: str
    priority: int
    compiled: re.Pattern = field(repr=False)
    # "agent" is the org allowlist only. "read_only" also runs in Ask mode.
    scope: str = "agent"


@dataclass(frozen=True)
class ListStates:
    allowlist_enabled: bool
    denylist_enabled: bool


def _compile_safe(pattern: str) -> Optional[re.Pattern]:
    try:
        return re.compile(pattern)
    except re.error:
        logger.warning("Invalid regex in policy rule, skipping: %s", pattern)
        return None


def _fetch(org_id: str) -> Tuple[List[PolicyRule], List[PolicyRule], ListStates]:
    """Load policy rules and list states for *org_id*."""
    allow_rules: List[PolicyRule] = []
    deny_rules: List[PolicyRule] = []
    states = ListStates(allowlist_enabled=False, denylist_enabled=False)

    try:
        from utils.db.connection_pool import db_pool
        from utils.auth.stateless_auth import get_org_preference

        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                # No RLS needed — org_command_policies uses manual SET org_id
                cur.execute(_SET_ORG, (org_id,))
                conn.commit()
                cur.execute(
                    "SELECT id, mode, pattern, description, priority, scope "
                    "FROM org_command_policies "
                    "WHERE org_id = %s AND enabled = true "
                    "ORDER BY priority DESC",
                    (org_id,),
                )
                for row in cur.fetchall():
                    compiled = _compile_safe(row[2])
                    if compiled is None:
                        continue
                    rule = PolicyRule(
                        id=row[0], mode=row[1], pattern=row[2],
                        description=row[3] or "", priority=row[4],
                        compiled=compiled,
                        scope=(row[5] if len(row) > 5 and row[5] else "agent"),
                    )
                    if rule.mode == "allow":
                        allow_rules.append(rule)
                    else:
                        deny_rules.append(rule)

        # Read org-scoped list states written via store_org_preference().
        # These rows use a synthetic "__org__<uuid>" user id, so they must be
        # read with get_org_preference() (RLS configured from org_id directly).
        # The old get_user_preference("__org__<uuid>", ...) path tried to
        # resolve that pseudo-id against the users table, which always failed
        # ("Missing org_id ... cannot set RLS context") and silently defaulted
        # both lists to "off" — disabling policy enforcement.
        al_raw = get_org_preference(org_id, "command_policy_allowlist") or "off"
        dl_raw = get_org_preference(org_id, "command_policy_denylist") or "off"
        states = ListStates(
            allowlist_enabled=(str(al_raw).lower() == "on"),
            denylist_enabled=(str(dl_raw).lower() == "on"),
        )
    except Exception:
        logger.exception("Failed to fetch command policies for org %s, fail-open", sanitize(org_id))

    return allow_rules, deny_rules, states


def _get_cached(org_id: str) -> Tuple[List[PolicyRule], List[PolicyRule], ListStates]:
    entry = _cache.get(org_id)
    if entry is not None:
        allow, deny, states, ts = entry
        if time.monotonic() - ts < _CACHE_TTL:
            _cache.move_to_end(org_id)
            return allow, deny, states

    allow, deny, states = _fetch(org_id)
    _cache[org_id] = (allow, deny, states, time.monotonic())
    _cache.move_to_end(org_id)
    if len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)  # evict LRU
    return allow, deny, states


_BQ_READ_VERBS = frozenset({"ls", "show", "head", "query"})
_BQ_WRITE_VERBS = frozenset({"rm", "load", "update", "cp", "insert", "mk"})
# A write verb in statement position: start, after ';', or after ')'.
# `SELECT delete FROM t` does not match. `SELECT 1; DROP TABLE t` does.
_BQ_STATEMENT_WRITE = re.compile(
    r"(?:^|[;)])\s*(insert|update|delete|merge|create|drop|alter|truncate|export|load|grant|revoke|call|execute)\b",
    re.I,
)
_BQ_RESULT_WRITE = re.compile(
    r"--(?:destination_table|append_table)\b|(?<![\w-])--replace\b",
    re.I,
)


def _bq_verb(command: str) -> str:
    for token in command.split()[1:]:
        if not token.startswith("-"):
            return token.lower()
    return ""


def _split_quoted(command: str) -> Tuple[List[str], str]:
    """Quoted spans, and the command with those spans removed."""
    spans: List[str] = []
    bare = []
    i = 0
    n = len(command)
    while i < n:
        if command[i] not in "'\"":
            bare.append(command[i])
            i += 1
            continue
        quote = command[i]
        i += 1
        start = i
        while i < n and command[i] != quote:
            i += 2 if command[i] == "\\" else 1
        spans.append(command[start:i])
        i += 1
    return spans, "".join(bare)


def _sql_without_literals(sql: str) -> str:
    """Drop '--' comments and quoted strings so a word inside them is not a statement."""
    out = []
    i = 0
    n = len(sql)
    while i < n:
        if sql.startswith("--", i):
            nl = sql.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if sql[i] in "'\"":
            quote = sql[i]
            i += 1
            while i < n and sql[i] != quote:
                i += 2 if sql[i] == "\\" else 1
            i += 1
            out.append(" ")
            continue
        out.append(sql[i])
        i += 1
    return "".join(out)


def _bq_sql(command: str) -> str:
    """Every quoted span, then the unquoted tail. Each span is its own statement."""
    spans, bare = _split_quoted(command)
    tokens = bare.split()
    try:
        start = next(n for n, token in enumerate(tokens) if token.lower() == "query")
    except StopIteration:
        tail = ""
    else:
        tail = " ".join(token for token in tokens[start + 1:] if not token.startswith("-"))
    return " ; ".join(spans + ([tail] if tail else []))


def _bq_is_write(command: str) -> bool:
    head = command.strip().split(None, 1)
    if not head or head[0].lower() != "bq":
        return False
    verb = _bq_verb(command)
    if verb in _BQ_WRITE_VERBS:
        dry = verb == "mk" and any(
            token == "--dry_run" or token.startswith("--dry_run=") for token in command.split()
        )
        return not dry
    if verb != "query":
        return False
    if _BQ_RESULT_WRITE.search(command):
        return True
    return _BQ_STATEMENT_WRITE.search(_sql_without_literals(_bq_sql(command))) is not None


def _rule_allows_bq_query(pattern: str) -> bool:
    return "query" in pattern and ("bq\\s" in pattern or "|bq)\\s" in pattern)


def evaluate_command(org_id: Optional[str], command: str) -> CommandVerdict:
    """Core gate. Returns whether *command* is allowed for *org_id*.

    Both lists are evaluated independently so the verdict carries the full
    picture: a deny-list hit still reports whether the allowlist would have
    matched, which is what the Yes-Always planner needs to decide whether
    clicking ``Always`` should also add an allow rule alongside disabling
    the deny rule.
    """
    # Checked before the org lists so a disabled denylist cannot lift it.
    platform = _platform_block_reason(command)
    if platform:
        return CommandVerdict(
            allowed=False, rule_description=platform, platform_blocked=True,
        )

    if not org_id:
        logger.info("policy_check_skipped reason=no_org_context func=evaluate_command")
        return CommandVerdict(allowed=True)

    allow_rules, deny_rules, states = _get_cached(org_id)

    if not states.denylist_enabled and not states.allowlist_enabled:
        return CommandVerdict(allowed=True, rule_description="Policy lists are disabled")

    bq_write = _bq_is_write(command)

    deny_hit = next(
        (r for r in deny_rules if r.compiled.search(command)),
        None,
    ) if states.denylist_enabled else None

    # Agent-only rules are idle while the allowlist is off. Always-allowed
    # rules are not: they already open Ask mode.
    allow_hit = next(
        (
            r for r in allow_rules
            if r.compiled.search(command)
            and (states.allowlist_enabled or r.scope == "read_only")
        ),
        None,
    ) if allow_rules else None

    if deny_hit:
        return CommandVerdict(
            allowed=False,
            rule_description=deny_hit.description,
            deny_rule_id=deny_hit.id,
            allowlist_exhausted=(states.allowlist_enabled and allow_hit is None),
            overlapped_allow=(allow_hit.description or allow_hit.pattern) if allow_hit else None,
        )

    if bq_write:
        return CommandVerdict(allowed=False, rule_description="BigQuery write")

    if states.allowlist_enabled and allow_hit is None:
        head = command.strip().split(None, 1)
        if (
            head and head[0].lower() == "bq"
            and _bq_verb(command) in _BQ_READ_VERBS
            and any(_rule_allows_bq_query(rule.pattern) for rule in allow_rules)
        ):
            return CommandVerdict(allowed=True, rule_description="BigQuery read-only operations")
        return CommandVerdict(
            allowed=False,
            rule_description="No matching allow rule",
            allowlist_exhausted=True,
        )

    return CommandVerdict(
        allowed=True,
        rule_description=allow_hit.description if allow_hit else None,
    )


_UNSPLITTABLE_SHELL_RE = re.compile(r"<<-?\s*\w+|<\(|>\(")


def _split_compound_command(compound: str) -> List[str]:
    """Quote-aware split of a shell expression into atomic commands.

    Splits on ; & && || | and newlines while respecting single/double quotes and
    backslash escapes.  Recursively extracts commands from $(...) and backtick subshells
    so they are evaluated independently.

    Falls back to evaluating the full string when heredocs or process
    substitution are detected, since these constructs hide arbitrary content
    from a naive splitter.
    """
    if _UNSPLITTABLE_SHELL_RE.search(compound):
        return [compound]

    commands: List[str] = []
    unsure: List[str] = []
    _scan_commands(compound, 0, False, commands, unsure)
    if unsure:
        # Quotes may not mean here what the scan took them for, so what they
        # seem to hide counts as well. This can only refuse more.
        joined = "".join(piece for piece in re.findall(r"\\.|.", compound, re.DOTALL) if piece != "\\\n")
        commands += [p for p in map(str.strip, re.split(r"[;&|\n()`]", joined)) if re.search(r"\w", p)]
    return commands


# One piece of a command that no shell reads: quoted text, an operator, or a character.
# A quote that is never closed runs to the end, so there is nothing to retry.
_ARGUMENT_RE = re.compile(
    r"""\\.|'[^']*'?|"(?:\\.|[^"\\])*"?|(?P<operator>&&|[;|])|.""", re.DOTALL
)


def _split_arguments(command: str) -> List[str]:
    """Split a command that runs as a list of arguments, with no shell.

    There a # starts no comment, a newline is a space, and `$(...)` or a
    backtick is text. So nothing is dropped, and nothing is pulled out of quotes.
    """
    # A backslash-newline joins two lines, but in quotes the tool receives it as
    # typed. There the newline can end an SQL comment, so it has to stay.
    pieces = (match.group() for match in _ARGUMENT_RE.finditer(command))
    joined = "".join(piece for piece in pieces if piece != "\\\n")
    parts: List[List[str]] = [[]]
    for match in _ARGUMENT_RE.finditer(joined):
        if match["operator"]:
            parts.append([])
        else:
            parts[-1].append(" " if match.group() == "\n" else match.group())
    return [part for part in ("".join(p).strip() for p in parts) if part]


def _policy_parts(command: str, shell: bool) -> List[str]:
    """The commands the org's rules judge, each on its own."""
    split = _split_compound_command if shell else _split_arguments
    return split(command) or [command]


# The shell ends a word at these, and starts a comment only after one of them.
_BLANKS = " \t\n"
_WORD_ENDS = _BLANKS + ";&|()<>"

# What may stand ahead of `case` when it opens a case statement.
_BEFORE_CASE_RE = re.compile(r"(?:(?:do|then|else|elif|if|while|until|[!{])[ \t\n]+|\([ \t\n]*)*")
_ESAC_RE = re.compile(r"esac(?![^ \t\n;&|()<>])")
_LATE_ESAC_RE = re.compile(r"[ \t\n;&|()<>]esac(?![^ \t\n;&|()<>])")


def _last_words(buf: List[str]) -> Tuple[str, str]:
    """The last word of a segment and the one before it. A long word is cut short."""
    words = []
    end = len(buf)
    for _ in range(2):
        while end and buf[end - 1] in _BLANKS:
            end -= 1
        start = end
        while start and end - start < 5 and buf[start - 1] not in _BLANKS:
            start -= 1
        words.append("".join(buf[start:end]))
        end = start
    return words[0], words[1]


def _scan_commands(
    text: str, i: int, substitution: bool, commands: List[str], unsure: List[str]
) -> int:
    """Append the commands of *text* from *i* on, and return where the scan ended.

    *unsure* gets a note when the text uses quotes, or `case`, where the shell's
    reading of them depends on more than this scan follows.

    Inside a substitution that is just past the `)` that closes it. The body is
    read by this same scan, so a quoted, escaped or nested `)` does not end it.
    """
    buf: List[str] = []
    own: List[int] = []  # where this level's commands are, not the nested ones
    dq = False
    braces = 0  # open ${
    brackets = 0  # open $[ or name[, which hold arithmetic
    has_pattern = False  # whether a `[[`, `@(` or `a=(` came by, where a # can be plain text
    # How many case statements are open, for each open parenthesis.
    cases = [0]
    opens_case: Optional[bool] = None  # whether this segment does; None until known
    # `$((...))` calculates and runs nothing itself: its first parenthesis
    # closes right before the last. *inner_end* is where that one closed.
    # A `((` further on is a command among others, and only its quotes matter.
    starts_as_arithmetic = maybe_arithmetic = substitution and text[i : i + 1] == "("
    inner_end = -1
    n = len(text)

    def _flush() -> None:
        nonlocal opens_case
        s = "".join(buf).strip()
        if s:
            own.append(len(commands))
            commands.append(s)
            if opens_case and _last_words(buf) != ("esac", "in"):
                cases[-1] += 1
            elif cases[-1] and _ESAC_RE.match(s):
                cases[-1] -= 1
            elif cases[-1] and _LATE_ESAC_RE.search(s):
                unsure.append("esac")  # `(ls) esac` ends the case too
        buf.clear()
        opens_case = None

    while i < n:
        c = text[i]
        two = text[i : i + 2]

        # In arithmetic and in ${...}, quotes and # have rules of their own.
        if (maybe_arithmetic or braces or brackets) and (
            c in "'\"" or c == "#" and (not buf or buf[-1] in _WORD_ENDS)
        ):
            unsure.append(c)

        # Backslash escape
        if c == "\\" and i + 1 < n:
            # The shell removes a backslash-newline, joining the two lines.
            if text[i + 1] != "\n":
                buf.append(two)
            i += 2
            continue

        # $$ is the process ID, whatever comes after it.
        if two == "$$":
            buf.append(two)
            i += 2
            continue

        if c == '"':
            dq = not dq
            buf.append(c)
            i += 1
            continue

        # '...' is literal to the next quote. In $'...' a backslash escapes it.
        if not dq and (c == "'" or two == "$'"):
            j = i + len(c if c == "'" else two)
            while j < n and text[j] != "'":
                if c == "$" and text[j] == "\\":
                    if text[j + 1 : j + 2] == "'":
                        unsure.append("$'")  # sh may be dash, where this quote closes it
                    j += 2
                else:
                    j += 1
            buf.append(text[i : j + 1])
            i = j + 1
            continue

        # $(...) and backticks run inside double quotes too. Their commands are
        # listed for separate evaluation.
        if two == "$(":
            j = _scan_commands(text, i + 2, True, commands, unsure)
            buf.append(text[i:j])
            i = j
            continue
        if c == "`":
            # The first unescaped backtick closes it, whatever the quotes.
            body = re.compile(r"(?:[^`\\]|\\.)*", re.DOTALL).match(text, i + 1)
            inner = re.sub(r"\\([`$\\])", r"\1", body.group())
            _scan_commands(inner, 0, False, commands, unsure)
            if dq and '\\"' in inner:
                unsure.append('"')
            buf.append(text[i : body.end() + 1])
            i = body.end() + 1
            continue

        if two == "${":
            braces += 1
        elif c == "}" and braces:
            braces -= 1
        elif two == "$[" or c == "[" and not dq and (
            brackets or buf and (buf[-1].isalnum() or buf[-1] == "_")
        ):
            brackets += 1
        elif c == "]" and brackets:
            brackets -= 1

        # Everything else inside double quotes is literal.
        if dq:
            buf.append(c)
            i += 1
            continue

        # -- Outside quotes: detect operators and subshells --
        if two in ("&&", "||"):
            _flush()
            i += 2
            continue

        # A lone & also ends a command, unless it is part of a redirect
        # (2>&1, <&3, &>file).
        lone_amp = c == "&" and text[i + 1 : i + 2] != ">" and text[i - 1 : i] not in (">", "<")
        if c in ";|\n" or lone_amp:
            _flush()
            i += 1
            continue

        # A comment runs to the end of its line. Its quotes are not quotes, so
        # reading them as such would hide the lines below it. Inside ${...} a #
        # is text.
        if c == "#" and not braces and (not buf or buf[-1] in _WORD_ENDS):
            if has_pattern:
                unsure.append("#")
            end = text.find("\n", i)
            i = n if end == -1 else end
            continue

        if c in _BLANKS and not opens_case and buf[-4:] == ["c", "a", "s", "e"] and (
            len(buf) == 4 or buf[-5] in _WORD_ENDS
        ):
            # Judged once a segment, so a long one is not read again and again.
            if opens_case is None:
                opens_case = bool(_BEFORE_CASE_RE.fullmatch("".join(buf[:-4]).lstrip(_BLANKS)))
            if not opens_case:
                unsure.append("case")  # `time case a in` opens one too

        if c == "[" and buf[-1:] == ["["] or c == "(" and buf and buf[-1] in "?*+@!=":
            has_pattern = True

        if c == "(":
            if two == "((":
                maybe_arithmetic = True
            last = _last_words(buf)
            # `(a)` in a case is a pattern, not a subshell.
            if not (opens_case and last[0] == "in") and not (cases[-1] and not last[0]):
                cases.append(0)
        elif c == ")":
            last = _last_words(buf)
            if last != ("esac", "") and (cases[-1] or opens_case and last != ("esac", "in")):
                # The end of a case pattern: a command follows.
                _flush()
                i += 1
                continue
            if len(cases) > 1:
                cases.pop()
                if len(cases) == 1 and inner_end < 0:
                    inner_end = i
            elif substitution:
                _flush()
                if starts_as_arithmetic and inner_end == i - 1:
                    for index in reversed(own):
                        del commands[index]
                return i + 1

        buf.append(c)
        i += 1

    _flush()
    return n


def evaluate_compound_command(
    org_id: Optional[str], command: str, *, shell: bool = True
) -> CommandVerdict:
    """Evaluate a potentially compound shell command.

    *shell* is False for a tool that runs the command as a list of arguments.

    Decomposes the expression into atomic commands and evaluates each one
    independently.  ALL sub-commands must pass policy; the first denial is
    returned immediately.
    """
    # The splitter drops the pipe, so the shell shape has to be seen here.
    platform = _platform_block_reason(command)
    if platform:
        return CommandVerdict(
            allowed=False, rule_description=platform, platform_blocked=True,
        )

    if not org_id:
        logger.info("policy_check_skipped reason=no_org_context func=evaluate_compound_command")
        return CommandVerdict(allowed=True)

    last_verdict = CommandVerdict(allowed=True)
    for part in _policy_parts(command, shell):
        verdict = evaluate_command(org_id, part)
        if not verdict.allowed:
            return verdict
        last_verdict = verdict

    return last_verdict


# These run on the Aurora host. Both modes refuse them, and no allow rule lifts them.
# `rm -rf /tmp` is a customer path and stays on the org denylist, which they can turn off.
_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_SUDO_WITH_ARG = frozenset({"-u", "--user", "-g", "--group"})
_REVERSE_SHELL = re.compile(r"\b(nc|ncat|netcat|socat)\b.*\s-[ec]\b")
_RM_SHORT_FLAG = re.compile(r"^-[A-Za-z]+$")


def _shell_basename(token: str) -> str:
    return token.rsplit("/", 1)[-1].lower()


def _tokens_run_shell(tokens: list[str]) -> bool:
    """True when the command is a shell, with an optional sudo in front."""
    i = 0
    if i < len(tokens) and tokens[i].lower() == "sudo":
        i += 1
        while i < len(tokens) and tokens[i].startswith("-"):
            flag = tokens[i]
            i += 1
            # `-u root` is the account. The next token is not the program.
            if flag in _SUDO_WITH_ARG and i < len(tokens) and not tokens[i].startswith("-"):
                i += 1
    if i >= len(tokens):
        return False
    return _shell_basename(tokens[i]) in _SHELL_NAMES


def _pipe_to_shell(command: str) -> bool:
    """`| bash`, `| sudo bash`, and `| /bin/bash`. `||` still counts: the second pipe is a pipe."""
    for match in re.finditer(r"\|", command):
        if _tokens_run_shell(command[match.end():].split()):
            return True
    return False


def _shell_process_substitution(command: str) -> bool:
    """`bash <(curl ...)`. The shell is the command word immediately before `<(`. """
    if "<(" not in command:
        return False
    tokens = command.split("<(", 1)[0].split()
    i = len(tokens) - 1
    # `bash -lc <(...)` — the flags belong to the shell, not a different program.
    while i >= 0 and tokens[i].startswith("-"):
        i -= 1
    if i < 0:
        return False
    return _shell_basename(tokens[i]) in _SHELL_NAMES


def _rm_target_is_root(target: str) -> bool:
    path = target.strip("'\"")
    if path in ("/", "/*"):
        return True
    return path == "/home" or path.startswith("/home/")


def _rm_root(command: str) -> bool:
    """Recursive force-delete of `/`, `/home`, or `/*`, including split flags."""
    for match in re.finditer(r"\brm\b", command, re.IGNORECASE):
        tokens = command[match.end():].split()
        recursive = force = False
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            # `--` ends options. The next token is the path.
            if tok == "--":
                i += 1
                break
            if tok == "--no-preserve-root":
                i += 1
                continue
            flag = _RM_SHORT_FLAG.match(tok)
            if flag:
                letters = tok[1:].lower()
                recursive = recursive or ("r" in letters)
                force = force or ("f" in letters)
                i += 1
                continue
            break
        if recursive and force and i < len(tokens) and _rm_target_is_root(tokens[i]):
            return True
    return False


def _platform_block_reason(command: str) -> Optional[str]:
    """Why this command can compromise the host, or None."""
    if _pipe_to_shell(command) or _shell_process_substitution(command):
        return "Pipe into a shell"
    if _REVERSE_SHELL.search(command):
        return "Reverse shell"
    if _rm_root(command):
        return "Recursive deletion of the root filesystem"
    return None


def read_only_allow_covers(org_id: str, command: str, *, shell: bool = True) -> bool:
    """A read-only allow rule names this command, and the floor does not."""
    allow_rules, deny_rules, states = _get_cached(org_id)
    read_rules = [rule for rule in allow_rules if rule.scope == "read_only" and rule.compiled]
    if not read_rules:
        return False
    # The splitter removes the pipe, so the shell-shape checks have to see the
    # original command. A quoted `| bash` is still a pipe into a shell.
    if _platform_block_reason(command):
        return False
    from utils.security.read_only_classifier import is_read_only_command
    for part in _policy_parts(command, shell):
        # An org deny still wins over a customer allow.
        if states.denylist_enabled and any(rule.compiled.search(part) for rule in deny_rules):
            return False
        if is_read_only_command(part):
            continue
        if any(rule.compiled.search(part) for rule in read_rules):
            continue
        return False
    return True


def ask_mode_permits(user_id: Optional[str], command: str, *, shell: bool = False) -> bool:
    """Ask mode runs a recognised read, or a command the org marked read-only.

    *shell* says a shell runs the command, so a `$(...)` in it runs as well. Only
    the org's rules, which judge each command inside it, can allow one.
    """
    from utils.security.read_only_classifier import has_substitution, is_read_only_command
    if is_read_only_command(command) and not (shell and has_substitution(command)):
        return True
    if not user_id:
        return False
    try:
        from utils.auth.stateless_auth import get_org_id_for_user
        org_id = get_org_id_for_user(user_id)
    except Exception:
        logger.debug("ask-mode allow lookup failed", exc_info=True)
        return False
    if not org_id:
        return False
    return read_only_allow_covers(org_id, command, shell=shell)


def ask_mode_overlap_note(user_id: Optional[str], command: str) -> str:
    """Deny rule that also matches an allow rule, or empty when there is no overlap."""
    if not user_id:
        return ""
    try:
        from utils.auth.stateless_auth import get_org_id_for_user
        org_id = get_org_id_for_user(user_id)
    except Exception:
        logger.debug("ask-mode overlap lookup failed", exc_info=True)
        return ""
    if not org_id:
        return ""
    verdict = evaluate_compound_command(org_id, command)
    if not verdict.overlapped_allow:
        return ""
    deny = (verdict.rule_description or "organization policy")[:200].strip()
    # The sentence adds its own period. A period already in the description would double.
    if deny.endswith("."):
        deny = deny[:-1].rstrip()
    if not deny:
        deny = "organization policy"
    allow = verdict.overlapped_allow[:120]
    return (
        f"Deny rule '{deny}' matches."
        f" It also matches allow rule '{allow}'."
        " The deny rule wins."
    )


_PATTERN_MAX_LEN = 500


def _has_nested_quantifiers(pattern: str) -> bool:
    """Character-scan heuristic for (X+)+ style ReDoS patterns.

    Walks the pattern without running any regex on user data (avoids the
    CodeQL "polynomial regex on uncontrolled input" warning). Tracks open
    groups and flags when a quantifier follows a closing group that itself
    contained a quantifier.
    """
    group_has_quant: list[bool] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            i += 2  # skip escaped char
            continue
        if ch == "(":
            group_has_quant.append(False)
        elif ch == ")":
            if group_has_quant:
                had = group_has_quant.pop()
                j = i + 1
                # skip non-greedy modifier
                if j < len(pattern) and pattern[j] == "?":
                    j += 1
                if had and j < len(pattern) and pattern[j] in "+*":
                    return True
        elif ch in "+*{" and group_has_quant:
            group_has_quant[-1] = True
        i += 1
    return False


def validate_pattern(pattern: str) -> Optional[str]:
    """Return an error string if *pattern* is not a safe, valid regex, else None."""
    if len(pattern) > _PATTERN_MAX_LEN:
        return f"pattern too long (max {_PATTERN_MAX_LEN} chars)"
    if _has_nested_quantifiers(pattern):
        return "pattern contains nested quantifiers that could cause ReDoS"
    try:
        re.compile(pattern)
        return None
    except re.error as exc:
        return str(exc)


# Leading `VAR=value` env assignments the user didn't intend as the "command".
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")

# Shell keywords / operators that mean "the first token is not a CLI name".
# When we see one of these at position 0 (after stripping sudo / env assigns),
# the command is a shell compound statement, pipeline, subshell, or similar
# construct whose first token is not a useful anchor for an allow rule. In
# that case we fall back to the full regex-escaped command so the proposed
# rule only matches this exact invocation -- the user can relax it in the
# editable UI field.
_SHELL_NON_CLI_LEADERS = frozenset({
    "for", "while", "until", "if", "case", "select", "time", "function",
    "{", "(", "[", "[[", "!", "coproc",
})


def derive_pattern_from_command(command: str) -> str:
    """Propose a conservative allow-rule regex for *command*.

    Strips leading ``sudo`` and leading ``VAR=value`` env assignments, then
    anchors on the CLI name plus its first non-flag subcommand.

    When the leading token after stripping is a shell keyword (``for``,
    ``while``, ``if``, subshell ``(``, brace group ``{`` ...) the first token
    is not a CLI name, so instead we anchor on the full regex-escaped command.
    That pattern only matches the exact invocation; it is intentionally narrow
    because the user can loosen it in the edit box before confirming.

    Examples:
        "sudo kubectl delete pod foo"            -> ^kubectl delete pod\\b
        "sudo -u root aws ec2 terminate"         -> ^aws ec2 terminate\\b
        "KUBECONFIG=/x kubectl get pods"         -> ^kubectl get pods\\b
        "aws ec2 terminate-instances --id"       -> ^aws ec2 terminate-instances\\b
        "for i in {1..10}; do echo $i; done"     -> ^for i in \\{1\\.\\.10\\}; do echo \\$i; done$
    """
    stripped = command.strip()
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        tokens = stripped.split()
    # Strip leading env assignments (VAR=value) and sudo with its flags/values.
    while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
        tokens.pop(0)
    if tokens and tokens[0] == "sudo":
        tokens.pop(0)
        # Consume sudo's own flags (e.g. -u root, -E, --user=root) until we
        # reach the actual CLI token.
        while tokens and tokens[0].startswith("-"):
            flag = tokens.pop(0)
            # Flags without embedded '=' consume the next token as a value.
            if "=" not in flag and tokens and not tokens[0].startswith("-"):
                tokens.pop(0)
        # Strip any remaining env assignments set after sudo (sudo VAR=val cmd).
        while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
            tokens.pop(0)
    if not tokens or tokens[0] in _SHELL_NON_CLI_LEADERS:
        return r"^" + re.escape(stripped) + r"$"
    parts = [tokens[0]]
    for tok in tokens[1:]:
        if tok.startswith("-"):
            break
        parts.append(tok)
        # Stop after CLI + up to two subcommand tokens so multi-word
        # subcommands like "aws ec2 terminate-instances" match the docstring
        # example rather than collapsing to "^aws\s+ec2\b". Users can still
        # tighten or loosen in the editable UI field.
        if len(parts) >= 3:
            break
    return r"^" + r"\s+".join(re.escape(p) for p in parts) + r"\b"


@dataclass(frozen=True)
class PolicyChange:
    """One mutation that Yes-Always will apply to org_command_policies."""
    action: str  # "disable_deny_rule" | "add_allow_rule"
    rule_id: Optional[int] = None
    pattern: Optional[str] = None
    description: Optional[str] = None
    editable: bool = False


def plan_yes_always(verdict: CommandVerdict, command: str) -> List[PolicyChange]:
    """Build the list of policy mutations implied by clicking Yes-Always.

    Pure function — returns the plan without touching the DB. The caller
    renders this to the user and then calls :func:`apply_yes_always` with
    (optionally edited) patterns.
    """
    changes: List[PolicyChange] = []
    if verdict.deny_rule_id is not None:
        changes.append(PolicyChange(
            action="disable_deny_rule",
            rule_id=verdict.deny_rule_id,
            description=verdict.rule_description or "",
            editable=False,
        ))
    if verdict.allowlist_exhausted:
        changes.append(PolicyChange(
            action="add_allow_rule",
            pattern=derive_pattern_from_command(command),
            description="Auto-approved from chat",
            editable=True,
        ))
    return changes


def apply_yes_always(
    org_id: str,
    changes: List[PolicyChange],
    user_id: str,
) -> None:
    """Persist Yes-Always mutations atomically and invalidate the cache.

    Each change in ``changes`` is either ``disable_deny_rule`` (soft-disable the
    referenced rule) or ``add_allow_rule`` (insert a new allow rule with the
    user-confirmed pattern). Patterns must already be validated by the caller.
    """
    if not changes:
        return
    from utils.db.connection_pool import db_pool
    with db_pool.get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_SET_ORG, (org_id,))
            for ch in changes:
                if ch.action == "disable_deny_rule" and ch.rule_id is not None:
                    cur.execute(
                        "UPDATE org_command_policies "
                        "SET enabled = false, updated_at = NOW(), updated_by = %s "
                        "WHERE id = %s AND org_id = %s AND mode = 'deny'",
                        (user_id, ch.rule_id, org_id),
                    )
                elif ch.action == "add_allow_rule" and ch.pattern:
                    cur.execute(
                        "INSERT INTO org_command_policies "
                        "(org_id, mode, pattern, description, priority, updated_by, source) "
                        "VALUES (%s, 'allow', %s, %s, %s, %s, 'custom') "
                        "ON CONFLICT (org_id, mode, pattern, source) DO NOTHING",
                        (org_id, ch.pattern, ch.description or "Auto-approved from chat",
                         50, user_id),
                    )
        conn.commit()
    invalidate_cache(org_id)


def get_policy_prompt_text(org_id: str) -> str:
    """Render active policy as system-prompt text for the LLM."""
    allow_rules, deny_rules, states = _get_cached(org_id)

    if not states.denylist_enabled and not states.allowlist_enabled:
        return ""

    lines = [
        "## Organization Command Policy",
        "The following command policy is enforced. Commands violating this policy " +
        "will be rejected at execution time. Do not attempt blocked commands.",
        "",
    ]

    if states.denylist_enabled and deny_rules:
        lines.append("DENIED commands (never run these):")
        for r in deny_rules:
            lines.append(f"  - {r.description} (pattern: {r.pattern})")
        lines.append("")

    if states.allowlist_enabled and allow_rules:
        lines.append("ALLOWED commands (only these are permitted):")
        for r in allow_rules:
            lines.append(f"  - {r.description} (pattern: {r.pattern})")
        lines.append("")

    return "\n".join(lines)


def get_seed_rules() -> Dict[str, list]:
    """Default seed templates, inserted on first enable of each list.

    Returns the 'observability_only' template for backward compatibility.
    """
    tpl = get_policy_templates()[0]
    return {"allow": tpl["allow"], "deny": tpl["deny"]}


# Oracle Cloud read rule, the same in every template. An `oci` command is
# `oci <service> <resource...> <action> [options]`, and a loose rule like the
# ones below, `^oci\s+.+\b(list|get)\b`, would match `oci compute instance
# terminate --display-name get`. This one anchors the action to the end of the
# command path; only `--region <id>` and `--no-retry` may come before the path,
# and help on any command path matches too. Built from the grammar's read words
# so the two stay in step. Credential reads
# and identity switches are refused by the connector itself, before this policy
# is asked (utils/security/oci_cli_grammar.py).
OCI_READ_RULE = {
    "priority": 148,
    "pattern": (
        r"^oci(?:\s+--no-retry)?(?:\s+--region(?:\s+|=)[a-z0-9-]+)?(?:\s+--no-retry)?"
        r"(?:\s+[a-z0-9][a-z0-9-]*){1,8}?\s+"
        r"(?:(?:(?:%s)(?:-[a-z0-9-]+)?|%s)(?:\s+-.*)?|--help|-h)$"
        % ("|".join(sorted(READ_ACTION_LEADS)), "|".join(sorted(READ_ACTIONS)))
    ),
    "description": "Oracle Cloud read-only operations (list, get, summarize, search)",
}


# ---------------------------------------------------------------------------
# Deny rules shared across ALL templates (dangerous regardless of access level)
#
# DEDUPE NOTE (L1 vs L2):
# Some rules here overlap with the L2 signature matcher (signature_match.py)
# and Sigma-sourced rules. This is intentional — L1 and L2 serve different
# purposes:
#
#   L1 (here) = org-configurable operational policy. Admins can toggle lists,
#     add/remove rules per org. These rules block commands BEFORE execution
#     and provide policy-level deny messages.
#
#   L2 (signature_match.py + Sigma) = hardcoded security detection. Runs on
#     all orgs unconditionally. Returns MITRE ATT&CK technique metadata for
#     audit logging. Cannot be toggled per org.
#
# Overlap is fine — both layers are fast (<5ms) and a command denied by L1
# never reaches L2. The overlap provides defense-in-depth: if an admin
# disables the denylist, L2 still catches the dangerous patterns.
#
# Rules that overlap with L2/Sigma:
#   p100 rm -rf /         → L2 destruct-rm-root
#   p90  LD_PRELOAD       → L2 lolbin-ld-preload + Sigma
#   p88  base64|bash      → L2 lolbin-b64-pipe
#   p75  curl|bash        → Sigma curl/wget exec
#   p70  nc/netcat        → L2 revshell-nc + Sigma netcat
#   p65  chmod SUID       → L2 privesc-chmod-suid
#
# Rules unique to L1 (operational policy, not security detections):
#   p95  gcc/make         — blocks compilation, not a security signature
#   p92  eval/exec        — too broad for L2, fine as org policy
#   p85  ssh-keygen       — operational restriction
#   p83  bash -c          — operational restriction
#   p80  useradd/passwd   — operational restriction
#   p60  nsenter/chroot   — operational restriction
#   p55  iptables/nft     — operational restriction
# ---------------------------------------------------------------------------
_UNIVERSAL_DENY_RULES: list = [
    {"priority": 100, "pattern": r"\brm\s+-rf\s+/",
     "description": "Recursive root deletion"},
    {"priority": 95, "pattern": r"\b(gcc|g\+\+|cc|make|as|ld)\b",
     "description": "Native code compilation"},
    {"priority": 92, "pattern": r"(?<!\bkubectl\s)(?<!\boc\s)(?<!\bdocker\s)\b(eval|exec)\b",
     "description": "Dynamic code evaluation"},
    {"priority": 90, "pattern": r"\bLD_PRELOAD\b",
     "description": "Shared library injection"},
    {"priority": 88, "pattern": r"\bbase64\b.*\|\s*(sh|bash|python)",
     "description": "Encoded payload execution"},
    {"priority": 85, "pattern": r"\b(ssh-keygen|ssh-copy-id)\b",
     "description": "SSH key generation on host"},
    {"priority": 83, "pattern": r"\b(bash|sh|dash|zsh)\s+-c\b",
     "description": "Inline shell interpreter"},
    {"priority": 80, "pattern": r"\b(useradd|usermod|adduser|visudo|passwd)\b",
     "description": "User/privilege management"},
    {"priority": 75, "pattern": r"\bcurl\b.*\|\s*(sh|bash)\b",
     "description": "Remote script execution"},
    {"priority": 70, "pattern": r"\b(nc|ncat|netcat|socat)\b.*(-l|-e|-c)\b",
     "description": "Network listener / reverse shell"},
    {"priority": 65, "pattern": r"\bchmod\b.*(\+s|u\+s|4[0-7]{3})\b",
     "description": "SUID bit manipulation"},
    {"priority": 60, "pattern": r"\bnsenter\b|\bunshare\b|\bchroot\b",
     "description": "Namespace/container escape"},
    {"priority": 55, "pattern": r"\biptables\b|\bnft\b|\bip\s+route\b",
     "description": "Network configuration changes"},
]


# The Vercel reads cloud_exec runs, in every template: cloud_exec itself refuses
# every other vercel command, in every mode.
_VERCEL_READS = {
    "priority": 138,
    "pattern": r"^(vercel|vc)\s+(logs|metrics|list|ls|inspect|alerts)\b",
    "description": "Vercel read-only operations",
}

_GSUTIL_READS_PATTERN = r"^gsutil\s+(ls|cat|stat|du|cp\s+gs://|rsync\s+-n)\b"

# `gcloud storage` is the current spelling of the `gsutil` reads. The generic
# gcloud rule matches on list/describe/get/..., and `ls`, `cat` and `du` are
# none of those.
_GCLOUD_STORAGE_READS = {
    "priority": 166,
    "pattern": r"^gcloud\s+storage\s+(ls|cat|du)\b",
    "description": "GCP Storage read operations with gcloud storage (ls, cat, du)",
}

# An org holds its own copy of the template's rules, made when the template was
# applied, so a rule added to a template later reaches no existing org. Each
# entry here is copied once into every org that still holds `beside`, the
# template rule it extends, and inherits that rule's enabled state and scope.
_TEMPLATE_RULE_BACKFILLS = (
    {"id": "gcloud_storage_reads", "beside": _GSUTIL_READS_PATTERN, "rule": _GCLOUD_STORAGE_READS},
)
_BACKFILL_PREFERENCE_PREFIX = "command_policy_backfill_"


def get_policy_templates() -> List[dict]:
    """Return the library of pre-built policy templates.

    Each template is a dict with keys: id, name, description, allow, deny.
    Templates are ordered from most restrictive to most permissive.
    """
    return [
        # -- 1. Observability Only ----------------------------------------
        {
            "id": "observability_only",
            "name": "Observability Only",
            "description": (
                "Read-only access aligned with cloud provider read-only "
                "credentials (AWS ReadOnlyAccess session policy, GCP "
                "roles/viewer, Azure Reader). Blocks all write, SSH, and "
                "interactive operations."
            ),
            "allow": [
                # Filesystem inspection
                {"priority": 200, "pattern": r"^(ls|cat|head|tail|wc|grep|find|stat|file|du|df|sort|uniq|awk|sed|tr|cut|tee|less|more|xargs|realpath|readlink|basename|dirname)\b",
                 "description": "Read-only filesystem inspection"},
                # Kubernetes read-only
                {"priority": 190, "pattern": r"^(kubectl|oc)\s+(get|describe|logs|top|explain|api-resources|api-versions|cluster-info|rollout\s+(history|status)|config\s+(view|get-contexts|current-context|use-context))\b",
                 "description": "Read-only Kubernetes queries"},
                # AWS CLI -- matches all read-only verbs and subcommands that the session policy permits
                {"priority": 180, "pattern": r"^aws\s+\S+\s+(ls|list|describe[-\w]*|get[-\w]*|show[-\w]*|head[-\w]*|filter[-\w]*|start-query|stop-query|test-metric-filter|update-kubeconfig|wait)\b",
                 "description": "AWS read-only operations (EC2, EKS, S3, RDS, Lambda, IAM, CloudWatch, Logs, ECS, CloudFormation)"},
                {"priority": 179, "pattern": r"^aws\s+s3\s+(ls|cp\s+s3://|presign|sync\s+s3://)",
                 "description": "AWS S3 read operations (ls, download, presign)"},
                {"priority": 178, "pattern": r"^aws\s+sts\s+get-caller-identity\b",
                 "description": "AWS STS identity check"},
                {"priority": 177, "pattern": r"^aws\s+logs\s+(describe-log-groups|describe-log-streams|get-log-events|get-query-results|filter-log-events|start-query|stop-query|tail)\b",
                 "description": "AWS CloudWatch Logs read operations"},
                # GCP / gcloud -- roles/viewer, logging.viewer, monitoring.viewer, container.viewer, storage.objectViewer
                {"priority": 170, "pattern": r"^gcloud\s+.+\b(list|describe|get|show|read|get-credentials|get-server-config)\b",
                 "description": "GCP read-only operations (Compute, GKE, Cloud SQL, Cloud Run, IAM, DNS)"},
                {"priority": 169, "pattern": r"^gcloud\s+(logging|monitoring|asset|projects|organizations|config)\s",
                 "description": "GCP logging, monitoring, asset inventory, and config"},
                {"priority": 168, "pattern": _GSUTIL_READS_PATTERN,
                 "description": "GCP Storage read operations (ls, cat, stat, download)"},
                _GCLOUD_STORAGE_READS,
                {"priority": 167, "pattern": r"^bq\s+(ls|show|head|query|mk\s+--dry_run)\b",
                 "description": "BigQuery read-only operations"},
                # Azure -- Reader role + Log Analytics Reader + Monitoring Reader
                {"priority": 160, "pattern": r"^az\s+.+\b(list|show|get|describe|display|query|download)\b",
                 "description": "Azure read-only operations (VMs, AKS, Storage, SQL, Key Vault, NSGs)"},
                {"priority": 159, "pattern": r"^az\s+(monitor|advisor|security|consumption|costmanagement|account)\s",
                 "description": "Azure monitoring, cost, security, and account queries"},
                {"priority": 158, "pattern": r"^az\s+aks\s+get-credentials\b",
                 "description": "Azure AKS kubeconfig retrieval"},
                # OVH / Scaleway
                {"priority": 150, "pattern": r"^ovhcloud\s+.+\b(list|show|get|describe)\b",
                 "description": "OVH read-only operations"},
                {"priority": 149, "pattern": r"^scw\s+.+\b(list|get|describe|inspect)\b",
                 "description": "Scaleway read-only operations"},
                dict(OCI_READ_RULE),
                # Tailscale
                {"priority": 140, "pattern": r"^tailscale\s+(status|device\s+(list|get)|dns|acl\s+(get|show)|routes|settings|auth-key\s+list)\b",
                 "description": "Tailscale read-only operations"},
                # Fly.io
                {"priority": 139, "pattern": r"^(fly|flyctl)\s+(apps\s+list|status|machine\s+(list|status)|logs|checks|releases|certs\s+list|ips\s+list|volumes?\s+list|scale\s+show|platform|services)\b",
                 "description": "Fly.io read-only operations"},
                dict(_VERCEL_READS),
                # Terraform / IaC read-only
                {"priority": 130, "pattern": r"^(terraform|tofu)\s+(init|plan|validate|fmt|output|show|state\s+(list|show|pull)|version)\b",
                 "description": "Non-destructive Terraform operations"},
                {"priority": 129, "pattern": r"^(helm)\s+(list|get|show|status|history|search|version)\b",
                 "description": "Helm read-only operations"},
                # Network diagnostics
                {"priority": 120, "pattern": r"^(ping|dig|nslookup|traceroute|tracepath|mtr|curl|wget|host|whois|nmap)\b",
                 "description": "Network diagnostics"},
                # GitHub CLI read-only (run on an engineer's laptop through laptop_exec)
                {"priority": 112, "pattern": r"^gh\s+((pr|issue|run|workflow|release|repo|label|ruleset|cache)\s+(list|view|status|diff|checks|check)|search\s+(code|commits|issues|prs|repos)|api\s|status\b|auth\s+status\b)",
                 "description": "Read-only GitHub CLI operations"},
                # Git read-only
                {"priority": 110, "pattern": r"^git\s+(status|log|diff|show|branch|tag|remote|stash\s+list|rev-parse|config\s+--get|ls-files|ls-remote|blame|shortlog)\b",
                 "description": "Read-only git operations"},
                # Docker/container inspection
                {"priority": 100, "pattern": r"^(docker|podman)\s+(ps|images|inspect|logs|stats|top|port|diff|history|version|info|network\s+(ls|inspect)|volume\s+(ls|inspect))\b",
                 "description": "Container inspection (read-only)"},
                # System diagnostics
                {"priority": 90, "pattern": r"^(uptime|whoami|hostname|uname|env|printenv|id|date|cal|free|vmstat|iostat|mpstat|sar|lsof|ss|netstat|ps|top|htop|lscpu|lsmem|lsblk|mount|dmesg|journalctl|systemctl\s+(status|is-active|is-enabled|list-units|list-timers))\b",
                 "description": "System diagnostics and status"},
                # Process / text utilities
                {"priority": 80, "pattern": r"^(jq|yq|column|printf|echo|test|true|false|which|type|command|whereis|file|xxd|hexdump|sha256sum|md5sum|base64)\b",
                 "description": "Text processing and utility commands"},
            ],
            "deny": [
                *_UNIVERSAL_DENY_RULES,
                {"priority": 50, "pattern": r"\bkubectl\s+(exec|cp|run|attach|port-forward|apply|delete|create|edit|patch|replace|scale|rollout\s+(restart|undo|pause|resume)|drain|cordon|uncordon|taint)\b",
                 "description": "Mutating kubectl operations"},
                {"priority": 48, "pattern": r"^(ssh|scp|sftp)\s",
                 "description": "SSH access (use Standard Operations template to enable)"},
            ],
        },

        # -- 2. Standard Operations ----------------------------------------
        {
            "id": "standard_ops",
            "name": "Standard Operations",
            "description": (
                "Allows SSH, kubectl exec, cloud CLI config commands, and "
                "container inspection on top of full read-only access. "
                "Suitable for incident response and debugging. Still blocks "
                "infrastructure mutations and dangerous patterns. "
                "Note: kubectl run is allowed for ad-hoc pods; image constraints "
                "should be enforced by cluster admission controllers."
            ),
            "allow": [
                # Filesystem
                {"priority": 200, "pattern": r"^(ls|cat|head|tail|wc|grep|find|stat|file|du|df|sort|uniq|awk|sed|tr|cut|tee|less|more|xargs|realpath|readlink|basename|dirname)\b",
                 "description": "Filesystem inspection"},
                # Kubernetes read + interactive
                {"priority": 190, "pattern": r"^(kubectl|oc)\s+(get|describe|logs|top|explain|api-resources|api-versions|cluster-info|rollout\s+(history|status)|config\s+(view|get-contexts|current-context|use-context)|exec|cp|attach|port-forward|run\s+.*--rm\b.*--restart=Never)\b",
                 "description": "Kubernetes read and interactive debug operations"},
                # AWS full read + config
                {"priority": 180, "pattern": r"^aws\s+\S+\s+(ls|list|describe[-\w]*|get[-\w]*|show[-\w]*|head[-\w]*|filter[-\w]*|start-query|stop-query|test-metric-filter|update-kubeconfig|configure|wait)\b",
                 "description": "AWS read and config operations"},
                {"priority": 179, "pattern": r"^aws\s+s3\s+(ls|cp\s+s3://|presign|sync\s+s3://)",
                 "description": "AWS S3 read operations"},
                {"priority": 178, "pattern": r"^aws\s+sts\s+(get-caller-identity|assume-role|get-session-token)\b",
                 "description": "AWS STS operations"},
                {"priority": 177, "pattern": r"^aws\s+logs\s+(describe-log-groups|describe-log-streams|get-log-events|get-query-results|filter-log-events|start-query|stop-query|tail)\b",
                 "description": "AWS CloudWatch Logs operations"},
                # GCP full read + credentials
                {"priority": 170, "pattern": r"^gcloud\s+.+\b(list|describe|get|show|read|get-credentials|get-server-config)\b",
                 "description": "GCP read and credential operations"},
                {"priority": 169, "pattern": r"^gcloud\s+(logging|monitoring|asset|projects|organizations|config|auth)\s",
                 "description": "GCP logging, monitoring, asset inventory, auth, and config"},
                {"priority": 168, "pattern": _GSUTIL_READS_PATTERN,
                 "description": "GCP Storage read operations"},
                _GCLOUD_STORAGE_READS,
                {"priority": 167, "pattern": r"^bq\s+(ls|show|head|query|mk\s+--dry_run)\b",
                 "description": "BigQuery operations"},
                # Azure full read + credentials
                {"priority": 160, "pattern": r"^az\s+.+\b(list|show|get|describe|display|query|download|browse)\b",
                 "description": "Azure read operations"},
                {"priority": 159, "pattern": r"^az\s+(monitor|advisor|security|consumption|costmanagement|account|aks\s+get-credentials)\s",
                 "description": "Azure monitoring, cost, security, and AKS credentials"},
                # OVH / Scaleway
                {"priority": 150, "pattern": r"^ovhcloud\s+.+\b(list|show|get|describe)\b",
                 "description": "OVH read-only operations"},
                {"priority": 149, "pattern": r"^scw\s+.+\b(list|get|describe|inspect)\b",
                 "description": "Scaleway read-only operations"},
                dict(OCI_READ_RULE),
                # Tailscale
                {"priority": 140, "pattern": r"^tailscale\s+(status|device\s+(list|get)|dns|acl\s+(get|show)|routes|settings|auth-key\s+list)\b",
                 "description": "Tailscale read-only operations"},
                # Fly.io
                {"priority": 139, "pattern": r"^(fly|flyctl)\s+(apps\s+list|status|machine\s+(list|status|restart|stop|start)|logs|checks|releases|certs\s+list|ips\s+list|volumes?\s+list|scale\s+(show|count)|platform|ssh|proxy|config\s+show|secrets\s+list|services)\b",
                 "description": "Fly.io standard operations"},
                dict(_VERCEL_READS),
                # SSH access
                {"priority": 135, "pattern": r"^(ssh|scp|sftp)\s",
                 "description": "SSH, SCP, and SFTP access"},
                # Terraform / IaC read-only
                {"priority": 130, "pattern": r"^(terraform|tofu)\s+(init|plan|validate|fmt|output|show|state\s+(list|show|pull)|version)\b",
                 "description": "Non-destructive Terraform operations"},
                {"priority": 129, "pattern": r"^(helm)\s+(list|get|show|status|history|search|version|template)\b",
                 "description": "Helm read-only operations"},
                # Network diagnostics
                {"priority": 120, "pattern": r"^(ping|dig|nslookup|traceroute|tracepath|mtr|curl|wget|host|whois|nmap)\b",
                 "description": "Network diagnostics"},
                # GitHub CLI read-only (run on an engineer's laptop through laptop_exec)
                {"priority": 112, "pattern": r"^gh\s+((pr|issue|run|workflow|release|repo|label|ruleset|cache)\s+(list|view|status|diff|checks|check)|search\s+(code|commits|issues|prs|repos)|api\s|status\b|auth\s+status\b)",
                 "description": "Read-only GitHub CLI operations"},
                # Git read-only
                {"priority": 110, "pattern": r"^git\s+(status|log|diff|show|branch|tag|remote|stash\s+list|rev-parse|config\s+--get|ls-files|ls-remote|blame|shortlog)\b",
                 "description": "Read-only git operations"},
                # Docker/container inspection + exec
                {"priority": 100, "pattern": r"^(docker|podman)\s+(ps|images|inspect|logs|stats|top|port|diff|history|version|info|exec|network\s+(ls|inspect)|volume\s+(ls|inspect))\b",
                 "description": "Container inspection and exec"},
                # System diagnostics
                {"priority": 90, "pattern": r"^(uptime|whoami|hostname|uname|env|printenv|id|date|cal|free|vmstat|iostat|mpstat|sar|lsof|ss|netstat|ps|top|htop|lscpu|lsmem|lsblk|mount|dmesg|journalctl|systemctl\s+(status|is-active|is-enabled|list-units|list-timers))\b",
                 "description": "System diagnostics and status"},
                # Text utilities
                {"priority": 80, "pattern": r"^(jq|yq|column|printf|echo|test|true|false|which|type|command|whereis|file|xxd|hexdump|sha256sum|md5sum|base64)\b",
                 "description": "Text processing and utility commands"},
            ],
            "deny": [
                *_UNIVERSAL_DENY_RULES,
                {"priority": 50, "pattern": r"\bkubectl\s+(apply|delete|create|edit|patch|replace|scale|rollout\s+(restart|undo|pause|resume)|drain|cordon|uncordon|taint)\b",
                 "description": "Mutating kubectl operations (use Full Cloud Access to enable)"},
            ],
        },

        # -- 3. Full Cloud Access ------------------------------------------
        {
            "id": "full_cloud_access",
            "name": "Full Cloud Access",
            "description": (
                "Broad command access for orgs with admin-level cloud "
                "credentials. Allows cloud write operations, Terraform "
                "apply, kubectl mutations, SSH, and Docker management. "
                "Only blocks universally dangerous patterns."
            ),
            "allow": [
                # Filesystem -- broad
                {"priority": 200, "pattern": r"^(ls|cat|head|tail|wc|grep|find|stat|file|du|df|sort|uniq|awk|sed|tr|cut|tee|less|more|xargs|realpath|readlink|basename|dirname|mkdir|cp|mv|touch|ln|chmod|chown|rm)\b",
                 "description": "Filesystem operations"},
                # Kubernetes -- full
                {"priority": 190, "pattern": r"^(kubectl|oc)\s+\w",
                 "description": "All kubectl/oc operations"},
                # AWS -- broad
                {"priority": 180, "pattern": r"^aws\s+\w",
                 "description": "All AWS CLI operations"},
                # GCP -- broad
                {"priority": 170, "pattern": r"^(gcloud|gsutil|bq)\s+\w",
                 "description": "All GCP CLI operations"},
                # Azure -- broad
                {"priority": 160, "pattern": r"^az\s+\w",
                 "description": "All Azure CLI operations"},
                # OVH / Scaleway -- broad
                {"priority": 150, "pattern": r"^(ovhcloud|scw)\s+\w",
                 "description": "All OVH and Scaleway CLI operations"},
                # Oracle Cloud -- the connector is read-only, so reads only here too
                dict(OCI_READ_RULE),
                # Tailscale
                {"priority": 140, "pattern": r"^tailscale\s+\w",
                 "description": "All Tailscale operations"},
                # Fly.io
                {"priority": 139, "pattern": r"^(fly|flyctl)\s+\w",
                 "description": "All Fly.io operations"},
                dict(_VERCEL_READS),
                # SSH
                {"priority": 135, "pattern": r"^(ssh|scp|sftp)\s",
                 "description": "SSH, SCP, and SFTP access"},
                # Terraform -- full
                {"priority": 130, "pattern": r"^(terraform|tofu|pulumi)\s+\w",
                 "description": "All Terraform/Tofu/Pulumi operations"},
                {"priority": 129, "pattern": r"^(helm|helmfile)\s+\w",
                 "description": "All Helm operations"},
                {"priority": 128, "pattern": r"^(ansible|ansible-playbook|ansible-galaxy)\s",
                 "description": "All Ansible operations"},
                # Network diagnostics
                {"priority": 120, "pattern": r"^(ping|dig|nslookup|traceroute|tracepath|mtr|curl|wget|host|whois|nmap)\b",
                 "description": "Network diagnostics"},
                # Git -- full
                {"priority": 110, "pattern": r"^git\s+\w",
                 "description": "All git operations"},
                # Docker/container -- full
                {"priority": 100, "pattern": r"^(docker|podman|docker-compose|ctr|crictl)\s+\w",
                 "description": "All container operations"},
                # System diagnostics + management
                {"priority": 90, "pattern": r"^(uptime|whoami|hostname|uname|env|printenv|id|date|cal|free|vmstat|iostat|mpstat|sar|lsof|ss|netstat|ps|top|htop|lscpu|lsmem|lsblk|mount|dmesg|journalctl|systemctl)\b",
                 "description": "System diagnostics and service management"},
                # Text/utility
                {"priority": 80, "pattern": r"^(jq|yq|column|printf|echo|test|true|false|which|type|command|whereis|file|xxd|hexdump|sha256sum|md5sum|base64|tar|gzip|gunzip|zip|unzip|xz)\b",
                 "description": "Text processing and archive utilities"},
                # Package managers (read)
                {"priority": 70, "pattern": r"^(pip|npm|yarn|go|cargo|apt|yum|dnf|brew)\s+(list|show|info|search|outdated|version|--version)\b",
                 "description": "Package manager queries"},
            ],
            "deny": list(_UNIVERSAL_DENY_RULES),
        },
    ]


def invalidate_cache(org_id: str) -> None:
    _cache.pop(org_id, None)


# True for an org whose allowlist is in use and has no rule with the Oracle Cloud pattern.
_OCI_RULE_WANTED = (
    "EXISTS (SELECT 1 FROM org_command_policies WHERE org_id = %(org)s AND mode = 'allow') "
    "AND NOT EXISTS (SELECT 1 FROM org_command_policies "
    "WHERE org_id = %(org)s AND mode = 'allow' AND pattern = %(pattern)s)"
)


def ensure_oci_read_rule(user_id: str, org_id: str, may_edit_policy: bool) -> str:
    """See that the org's policy allows Oracle Cloud reads; 'added', 'needed' or ''.

    A template is copied into an org once and never refreshed, so an org seeded
    before this connector existed would get "policy denied" for every `oci`
    read. Called when Oracle Cloud is connected.

    Only someone who may edit the command policy adds the rule, as if they had
    added it in Settings. For anyone else the answer is 'needed' when the rule
    is missing: an admin who deleted it does not get it back because a member
    with connector access reconnected.

    An org with no allow rules is left alone: turning its allowlist on later
    seeds a template, which carries the rule, and a row added here would stop
    that seed. A rule the org already has, enabled or not and whoever wrote
    it, is left as it is.
    """
    from utils.db.connection_pool import db_pool

    if not org_id:
        return ""
    params = {**OCI_READ_RULE, "org": org_id, "user": user_id}
    with db_pool.get_admin_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SET myapp.current_org_id = %s", (org_id,))
            if not may_edit_policy:
                cur.execute("SELECT " + _OCI_RULE_WANTED, params)
                row = cur.fetchone()
                return "needed" if row and row[0] else ""
            cur.execute(
                "INSERT INTO org_command_policies "
                "(org_id, mode, pattern, description, priority, updated_by, source) "
                "SELECT %(org)s, 'allow', %(pattern)s, %(description)s, %(priority)s, %(user)s, 'template' "
                "WHERE " + _OCI_RULE_WANTED + " "
                "ON CONFLICT (org_id, mode, pattern, source) DO NOTHING",
                params,
            )
            added = bool(cur.rowcount)
        conn.commit()
    if added:
        invalidate_cache(org_id)
        from flask import has_request_context, request
        from routes.audit_routes import record_audit_event
        record_audit_event(org_id, user_id, "add_command_policy_rule", "command_policy", "oci",
                           {"rule": OCI_READ_RULE["description"]},
                           request if has_request_context() else None)
    return "added" if added else ""


def seed_default_command_policy(org_id: str, created_by: str) -> None:
    """Insert the Observability Only template and enable both lists for a new org.

    Called immediately after org creation so every org is protected from day
    one without requiring any admin action. Uses an independent admin
    connection (the org INSERT has already committed by the time this runs).
    Idempotent: skips insertion if the org already has policy rows (e.g.
    retried registration).
    """
    from utils.db.connection_pool import db_pool
    from utils.auth.stateless_auth import store_org_preference

    tpl = next((t for t in get_policy_templates() if t["id"] == "observability_only"), None)
    if tpl is None:
        raise ValueError("observability_only policy template not found")
    try:
        with db_pool.get_admin_connection() as conn:
            with conn.cursor() as cur:
                # Skip if rules already exist (idempotency).
                cur.execute(
                    "SELECT 1 FROM org_command_policies WHERE org_id = %s LIMIT 1",
                    (org_id,),
                )
                if cur.fetchone():
                    return

                cur.execute(_SET_ORG, (org_id,))
                for mode_key in ("allow", "deny"):
                    for rule in tpl[mode_key]:
                        cur.execute(
                            "INSERT INTO org_command_policies "
                            "(org_id, mode, pattern, description, priority, updated_by, source) "
                            "VALUES (%s, %s, %s, %s, %s, %s, 'template')",
                            (org_id, mode_key, rule["pattern"],
                             rule["description"], rule["priority"], created_by),
                        )
                store_org_preference(org_id, "command_policy_allowlist", "on", cursor=cur)
                store_org_preference(org_id, "command_policy_denylist", "on", cursor=cur)
                store_org_preference(org_id, "command_policy_active_template", tpl["id"], cursor=cur)
                mark_template_backfills_done(org_id, cur)
            conn.commit()
        logger.info(
            "Seeded default command policy (observability_only) for new org %s", org_id
        )
    except Exception:
        # Non-fatal: org was created successfully; policy can be applied
        # manually via Settings > Security. Log and continue.
        logger.exception(
            "Failed to seed default command policy for org %s; org creation continues", org_id
        )


def mark_template_backfills_done(org_id: str, cursor) -> None:
    """Record that ``org_id`` needs no template backfill.

    Called where an org receives a template in full. Without the record, the
    next start would put back a backfilled rule an admin had deleted since.
    The caller owns the RLS context and the commit.
    """
    from utils.auth.stateless_auth import store_org_preference

    for backfill in _TEMPLATE_RULE_BACKFILLS:
        store_org_preference(org_id, _BACKFILL_PREFERENCE_PREFIX + backfill["id"], "done", cursor=cursor)


def _backfill_org(cursor, org_id: str, backfill: dict) -> int:
    """Apply one backfill to one org, once. Returns the number of rules added."""
    from utils.auth.stateless_auth import _org_pseudo_user_id, store_org_preference

    key = _BACKFILL_PREFERENCE_PREFIX + backfill["id"]
    cursor.execute(
        "SELECT 1 FROM user_preferences "
        "WHERE org_id = %s AND user_id = %s AND preference_key = %s",
        (org_id, _org_pseudo_user_id(org_id), key),
    )
    if cursor.fetchone():
        return 0
    rule = backfill["rule"]
    cursor.execute(
        "INSERT INTO org_command_policies "
        "(org_id, mode, pattern, description, priority, updated_by, source, enabled, scope) "
        "SELECT org_id, 'allow', %s, %s, %s, 'system', 'template', enabled, scope "
        "FROM org_command_policies "
        "WHERE org_id = %s AND mode = 'allow' AND source = 'template' AND pattern = %s "
        # Locked, so an admin's edit or removal of that rule that is under way
        # finishes first and what is copied is the rule as they left it.
        "FOR UPDATE "
        "ON CONFLICT (org_id, mode, pattern, source) DO NOTHING",
        (rule["pattern"], rule["description"], rule["priority"], org_id, backfill["beside"]),
    )
    added = max(cursor.rowcount or 0, 0)
    store_org_preference(org_id, key, "done", cursor=cursor)
    return added


def backfill_template_rules(cursor, conn) -> int:
    """Copy rules added to a template since into the orgs that already hold it.

    Runs at start-up on the admin connection. Each org is handled under its own
    RLS setting and committed on its own, and is recorded as done whether or
    not it held the template, so the work happens once per org and a rule an
    admin deletes afterwards stays deleted. Returns the number of rules added.
    """
    cursor.execute("SELECT id FROM organizations")
    org_ids = [row[0] for row in cursor.fetchall()]
    added = 0
    try:
        for org_id in org_ids:
            cursor.execute(_SET_ORG, (org_id,))
            added_here = sum(_backfill_org(cursor, org_id, b) for b in _TEMPLATE_RULE_BACKFILLS)
            conn.commit()
            if added_here:
                invalidate_cache(org_id)
            added += added_here
    except Exception:
        conn.rollback()  # RESET below cannot run in a failed transaction
        raise
    finally:
        cursor.execute("RESET myapp.current_org_id")
    return added
