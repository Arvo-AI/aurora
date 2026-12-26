"""Ask-mode read-only command classifier.

`is_read_only_command()` is the gate `ModeAccessController.ensure_cloud_command_allowed()`
uses to decide what a cloud CLI may run in Ask mode, which is the mode every
background RCA runs in. It answers one question — *is this a write?* — and defers
everything about *danger* to the shared guardrail layers (`signature_match`,
`command_policy`, the LLM judge) reached via `utils.auth.command_gate`.

It cannot delegate to those layers: they are HITL (there is no user to prompt
during a background RCA), org-configurable, and switchable off entirely, while
Ask mode still has to hold. Conversely `kubectl delete pod x` is a routine
operation no guardrail should block, yet it must fail here.

Design rules, in order of importance:

1. **Default deny.** An unknown operation, an unparseable command, or anything
   this module cannot confidently describe is *not* read-only.
2. **Gate on shape, never on a list of vendor names.** Enumerating CLIs breaks
   real providers the moment one is missing (OVH's RCA skill emits a bare
   `cloud project list`), and enumerating interpreters is a denylist that is
   always one entry behind. Allowlist the narrow thing (text filters) and let
   everything else fall through to the default deny.
3. **Classify the operation, not the command line.** Option names and values can
   never supply a verb.
"""

from __future__ import annotations

import re
import shlex
from typing import NamedTuple, Optional

from utils.security import target_flags, vercel_cli_grammar

# Verbs that read. A hyphenated operation matches on its leading word, so
# `describe-health-check` -> 'describe'.
READ_ONLY_VERBS = frozenset({
    'list', 'ls', 'describe', 'get', 'show', 'config', 'version', 'info',
    'status', 'read', 'view', 'help', 'logs', 'log', 'top', 'explain', 'diff',
    'search', 'query', 'export', 'devices', 'routes', 'settings', 'check',
})

# Verbs that mutate. Only a verb's leading word is matched, so the common
# hyphenated cloud mutations (`modify-*`, `terminate-*`) are listed explicitly.
WRITE_VERBS = frozenset({
    'delete', 'destroy', 'remove', 'rm', 'create', 'apply', 'update', 'set',
    'patch', 'replace', 'edit', 'scale', 'drain', 'cordon', 'uncordon', 'exec',
    'attach', 'port-forward', 'cp', 'run', 'restart', 'start', 'stop', 'add',
    'put', 'write', 'invoke', 'rollout', 'taint', 'label', 'annotate', 'login',
    'modify', 'terminate', 'reboot', 'enable', 'disable', 'detach', 'associate',
    'disassociate', 'register', 'deregister', 'authorize', 'revoke', 'import',
    'reset', 'restore', 'purge', 'promote', 'publish', 'cancel', 'deploy',
    'install', 'uninstall', 'upgrade', 'rollback', 'grant', 'resize', 'resume',
    'suspend', 'migrate', 'move', 'rename', 'reimage', 'redeploy', 'reinstall',
    # State toggles and un-prefixed mutations. `logs tag-log-group` and
    # `config unset` read like reads but write.
    'tag', 'untag', 'unset', 'clear', 'logout', 'activate', 'deactivate',
    'abort', 'flush', 'prune', 'truncate', 'drop', 'sync', 'push', 'upload',
    'send', 'trigger', 'bind', 'unbind', 'mount', 'unmount', 'use', 'switch',
    'swap', 'rotate', 'renew', 'force',
})

# Boolean switches take no value, so the token after them is still part of the
# operation (`kubectl --insecure-skip-tls-verify get pods` is a read). Every
# other option is assumed to consume its value, which keeps an option value from
# being mistaken for the verb. Ambiguous single-letter aliases are left out on
# purpose -- `-w` is `--watch` in kubectl but `--workspace` in az.
VALUELESS_FLAGS = frozenset({
    # kubectl
    '--all-namespaces', '--all', '--insecure-skip-tls-verify', '--no-headers',
    '--show-labels', '--show-kind', '--ignore-not-found', '--recursive',
    '--follow', '--previous', '--timestamps', '--watch', '--watch-only',
    '--prefix', '--force', '--now', '--wait', '--no-wait',
    # aws
    '--no-cli-pager', '--no-paginate', '--no-verify-ssl', '--no-sign-request',
    '--with-decryption', '--no-cli-auto-prompt', '--cli-auto-prompt',
    # az / gcloud
    '--only-show-errors', '--include-preview', '--show-details', '--yes',
    '--quiet', '--verbose', '--debug', '--help', '--version',
})

# A read-only command may pipe into a text filter, and nothing else. This is an
# allowlist on purpose: an unrecognised downstream program is refused rather than
# guessed at, which is what stops a legitimate read from being used as a payload
# source. `kubectl get cm evil -o jsonpath='{.data.sh}' | bash` has a perfectly
# read-only first segment but executes whatever the ConfigMap holds, and `bash`
# is not a write verb. Keeping this fail-closed means interpreters and exfil
# tools (sh, python, xargs, ssh, nc, tee, ...) need no enumeration -- they simply
# aren't filters.
DOWNSTREAM_FILTERS = frozenset({
    'grep', 'egrep', 'fgrep', 'rg', 'ag', 'ack', 'jq', 'yq', 'head', 'tail',
    'sort', 'uniq', 'wc', 'cut', 'tr', 'awk', 'gawk', 'sed', 'tac',
    'column', 'nl', 'rev', 'paste', 'fold', 'expand',
    'echo', 'printf', 'strings', 'od', 'hexdump', 'less', 'more', 'seq',
})

# Commands whose arguments are themselves a command: the verb this module would
# classify belongs to a nested invocation, or runs under different privileges, so
# the classification would not describe what actually executes. `bash -c "..."`
# needs no entry -- its payload is an option value, already excluded from the
# operation, leaving no verb at all.
COMMAND_WRAPPERS = frozenset({
    'sudo', 'doas', 'su', 'env', 'xargs', 'nohup', 'setsid', 'timeout',
    'watch', 'time', 'nice', 'ionice', 'stdbuf', 'script',
    # Shell builtins and launchers that run their argument as the command.
    'command', 'builtin', 'flock', 'chroot', 'nsenter', 'unshare', 'setpriv',
    'runuser', 'taskset', 'chrt', 'strace', 'ltrace', 'unbuffer', 'parallel',
    'busybox', 'systemd-run', 'prlimit', 'firejail',
})

# CLIs that take their operands as positional arguments after the verb, so the
# tokens to the right of the verb are resource names rather than operations
# (`kubectl logs update-cache-cronjob-xxx`). Everything else is assumed to spell
# its operation as the last positional, and gets every positional scanned for
# write verbs. Membership here only *relaxes* the scan, so an absent CLI
# over-blocks rather than under-blocks -- the safe direction for this gate.
OPERAND_POSITIONAL_CLIS = frozenset({'kubectl'})

# Boolean switches of one CLI only, where the same letter takes a value in
# another: `-q` is gcloud's --quiet and grep's, and `grep -q update` must keep
# reading `update` as the pattern it is.
CLI_VALUELESS_FLAGS = {
    'gcloud': frozenset({'-q', '--log-http', '--no-log-http', '--no-user-output-enabled'}),
}

# Command groups spelled like a write verb. `gcloud run` is Cloud Run, and the
# operation is what follows it: `run services describe` reads, `run deploy`
# writes. Without this the group name itself blocked every Cloud Run read. It
# applies only as the first word after the CLI (and its release track), so
# `kubectl run` and `gcloud scheduler jobs run` are still the writes they are.
#
# Each group lists the words that may stand between it and the read verb. That
# is an allowlist because the write scan cannot be trusted with what it does
# not know: `run jobs execute get-report` has no write verb in it, and its
# operand supplies a read one.
#
# `deploy` and `rollout` are the same case: Cloud Deploy, CodeDeploy and
# `kubectl rollout` are where "what was released, and when" is read, and the
# group name alone refused all of it. CodeDeploy's operations follow the group
# directly (`aws deploy list-deployments`), so nothing may stand between.
COMMAND_GROUPS = {
    'gcloud': {
        'run': frozenset({
            'services', 'revisions', 'jobs', 'executions', 'tasks',
            'domain-mappings', 'regions', 'worker-pools', 'multi-region-services',
        }),
        'deploy': frozenset({
            'delivery-pipelines', 'targets', 'releases', 'rollouts', 'job-runs',
            'automations', 'automation-runs', 'custom-target-types', 'deploy-policies',
        }),
    },
    'aws': {'deploy': frozenset()},
    'kubectl': {'rollout': frozenset()},
}
# Groups whose next word is the whole operation, and the ones that read.
# `kubectl rollout undo`, `pause` and `restart` are not all write verbs, and
# what follows them is a resource name that may read like a verb
# (`rollout undo deployment status-page`), so the action is named here and
# nothing after it is asked.
GROUP_READ_ACTIONS = {
    ('kubectl', 'rollout'): frozenset({'status', 'history'}),
}
RELEASE_TRACKS = frozenset({'alpha', 'beta'})

# Reads that have no generic read verb. Matched against the leading positionals
# in order, like the credential exemptions, so the words cannot be supplied from
# further along the command.
READ_OPERATIONS = (
    ('gsutil', 'cat'), ('gsutil', 'du'), ('gsutil', 'stat'),
    ('gcloud', 'storage', 'cat'), ('gcloud', 'storage', 'du'),
    ('kubectl', 'api-resources'), ('kubectl', 'api-versions'), ('kubectl', 'cluster-info'),
)

# A CLI's global options that take exactly one value. Ahead of a command
# group the scan has to know what an option does with the next word, and these
# are the ones it does.
CLI_VALUE_OPTIONS = {
    'gcloud': frozenset({
        '--project', '--account', '--format', '--verbosity', '--configuration',
        '--impersonate-service-account', '--billing-project',
    }),
    'aws': frozenset({'--region', '--profile', '--output'}),
    # Where a kubectl command says which cluster and namespace it means.
    'kubectl': frozenset({'-n', '--namespace', '--context', '--kubeconfig'}),
}

# Subcommand groups of the CLIs above whose operation continues one token
# further, so the relaxed scan must not stop at the group name. `kubectl config`
# reads, but `config set-context` / `delete-context` / `unset` rewrite the
# kubeconfig, and stopping at 'config' let every one of them through. The token
# after such a group is a real operation, never an operand name.
SUBCOMMAND_GROUPS = frozenset({'config'})

# Some reads mutate nothing but hand back usable credentials, keys, secrets,
# connection strings or bearer tokens. Ask mode must refuse them outright,
# including hyphenated forms whose leading word ('get') looks read-only. One
# credential word in the operation is enough: every provider spells these the
# same way (`az signalr key list`, `az functionapp keys list`, `aws sts
# get-session-token`), so this covers the long tail of services that an explicit
# per-service deny list keeps missing.
CREDENTIAL_WORDS = frozenset({
    'key', 'keys', 'credential', 'credentials', 'secret', 'secrets',
    'password', 'passwords', 'token', 'tokens', 'sas', 'kerberos',
})

# Fetching a kubeconfig only writes a local file and is the required first step
# of every managed-Kubernetes investigation, so it stays allowed. Matched against
# the leading positionals in order, never an unordered word set: otherwise
# `kubectl get secret x aks get credentials` would smuggle the exemption's words
# into scope and unlock a real secret read.
CREDENTIAL_WORD_EXEMPT = (
    ('az', 'aks', 'get-credentials'),
    ('aks', 'get-credentials'),  # provider prefix already stripped by the caller
    ('gcloud', 'container', 'clusters', 'get-credentials'),
    ('container', 'clusters', 'get-credentials'),
)

# Options that turn an ordinary read into a secret dump.
CREDENTIAL_FLAGS = frozenset({
    '--with-decryption',   # aws ssm get-parameter
    '--expand-keys',       # az iot hub policy show
    '--include-keys', '--show-keys', '--show-secrets', '--reveal',
})

# Credential reads that contain none of the CREDENTIAL_WORDS.
CREDENTIAL_READS = (
    # any provider: `show-connection-string` embeds the account key
    ('connection', 'string'),
    # gcloud
    ('iam', 'service', 'accounts', 'sign', 'jwt'),
    ('iam', 'service', 'accounts', 'sign', 'blob'),
    # aws
    ('sts', 'assume', 'role'),
    ('lightsail', 'get', 'instance', 'access', 'details'),
    ('cognito', 'idp', 'initiate', 'auth'),
)

# Shell control characters that start a new command.
_CONTROL_CHARS = '();<>|&`'

# Operation words are split on every separator a CLI uses to glue a resource type
# to something else, not just '-'. kubectl accepts `secret,pods`, `secret/my-tls`
# and `secrets.v1`, so splitting on '-' alone let a credential word hide inside a
# compound token.
_WORD_SEP = re.compile(r'[-.,/:=@]+')
# The same separators minus '-', for matching a token that *is* a credential
# word: hyphens are part of ordinary resource names (`api-key-service`).
_RESOURCE_SEP = re.compile(r'[.,/:=@]+')


def _split_words(token: str) -> list[str]:
    return [w for w in _WORD_SEP.split(token) if w]


class SegmentFacts(NamedTuple):
    """What one shell segment contributes to the classification."""

    executable: Optional[str]
    verb: Optional[str]
    write_verb: Optional[str]  # any write verb in the operation, not just the first
    operation: tuple  # positional args in order, for prefix-anchored matching
    words: frozenset  # every operation word, for the CREDENTIAL_READS combos
    credential_words: frozenset  # words the credential rules are matched against
    group_rejection: str = ''  # why a command group's rules refuse it, see COMMAND_GROUPS
    listed_read: bool = False  # one of READ_OPERATIONS, typed with no option inside it


# `$((1+2))` calculates and runs nothing. With a `$`, a backtick, a bracket or a
# parenthesis inside, it could, so only this plain form counts.
_ARITHMETIC_RE = re.compile(r'\$\(\([\w\s+*/%<>=!&|^~?:,.-]*\)\)')


def has_substitution(command: str) -> bool:
    """Whether a shell could run a command inside *command*: `$(...)` or backticks.

    The segments below keep a quoted `"$(...)"` as plain text, which is right for
    a tool that runs an argument list. A tool that runs a shell has to ask this too.
    """
    joined = _ARITHMETIC_RE.sub('0', command.replace('\\\n', ''))
    return '$(' in joined or '`' in joined


# Quoted text, an escaped character, or a single one, as a shell reads them.
# A quote that is never closed runs to the end.
_SHELL_PIECE_RE = re.compile(r"""\\.|\$'|'[^']*'?|"(?:\\.|[^"\\])*"?|.""", re.DOTALL)


def _misread_quoting(command: str) -> str:
    """Why shlex would read the quotes of *command* unlike a shell, or ''.

    Where the two differ, a command can hide in what looks like quoted text.
    """
    command = command.replace('\\\n', '')
    previous = ' '
    for match in _SHELL_PIECE_RE.finditer(command):
        piece = match.group()
        if piece == "$'" and '\\' in command[match.end():].partition("'")[0]:
            return "it has a backslash inside $'...'; use plain quotes"
        # To a shell, a quote in a comment is not a quote.
        if piece == '#' and (previous.isspace() or previous in _CONTROL_CHARS) and '\n' in command:
            return 'it has a comment in a command of several lines; leave the comment out'
        previous = piece
    return ''


def split_segments(command: str) -> Optional[list[list[str]]]:
    """Tokenize *command* and split it into shell segments.

    Returns ``None`` when the command must be refused outright: unbalanced
    quotes, or a redirection (which writes a file or an fd no matter how
    read-only the command producing the bytes is).
    """
    segments, _reason = _split_segments_or_reason(command)
    return segments


def _split_segments_or_reason(
    command: str,
) -> tuple[Optional[list[list[str]]], str]:
    """`split_segments`, plus why it refused, for the Ask-mode error message."""
    # Newlines separate commands but shlex treats them as plain whitespace, so
    # they are turned into an explicit separator first.
    lines = command.replace('\r', '\n')
    normalized = lines.replace('\n', ' ; ')
    misread = _misread_quoting(lines)
    if misread:
        return None, misread

    try:
        # punctuation_chars keeps `&&`, `||`, `|`, `;`, `(` and backticks as their
        # own tokens while leaving quoted operators (a KQL query's pipes) inside
        # the string they belong to.
        lexer = shlex.shlex(normalized, posix=True, punctuation_chars=_CONTROL_CHARS)
        lexer.whitespace_split = True
        # A tool that runs an argument list passes on what follows a #.
        lexer.commenters = ''
        raw_tokens = list(lexer)
    except ValueError:
        return None, 'it could not be parsed (check for an unbalanced quote)'

    segments: list[list[str]] = [[]]
    for token in raw_tokens:
        if token and all(c in _CONTROL_CHARS for c in token):
            # A redirection writes a file or an fd, which is a mutation.
            if '>' in token or '<' in token:
                return None, (
                    "it redirects with '%s', which writes a file regardless of "
                    'what produced the output' % token
                )
            segments.append([])
            continue
        segments[-1].append(token)

    trimmed = [seg for seg in segments if seg]
    if not trimmed:
        return None, 'it is empty'
    return trimmed, ''


def _program_of(tokens: list[str]) -> Optional[str]:
    """The program a segment starts with, before any option is interpreted."""
    for token in tokens:
        if token.startswith('-') or _is_assignment(token):
            continue
        return token.rsplit('/', 1)[-1].lower()
    return None


def _positionals(tokens: list[str]) -> list[tuple[int, str]]:
    """The positional arguments of one segment as (index in *tokens*, lowercased).

    Option names and their values are dropped so neither can supply the verb.
    """
    valueless = VALUELESS_FLAGS | CLI_VALUELESS_FLAGS.get(_program_of(tokens), frozenset())
    positionals: list[tuple[int, str]] = []
    skip_next = False
    for index, token in enumerate(tokens):
        # Everything after `--` is passed to the target process, not the CLI.
        if token == '--':
            break
        # Previous token was a value-taking flag, so this is its value.
        if skip_next:
            skip_next = False
            continue
        # `--flag value` consumes the next token; `--flag=value` and known
        # boolean switches do not.
        if token.startswith('-'):
            skip_next = '=' not in token and token.lower() not in valueless
            continue
        positionals.append((index, token.lower()))
    return positionals


def _operation_of(tokens: list[str]) -> list[str]:
    """Return the positional arguments of one segment, lowercased."""
    return [token for _, token in _positionals(tokens)]


def _program_index(operation) -> int:
    """Index of the program in *operation*, past any `VAR=value`; its length if none."""
    return next((i for i, token in enumerate(operation) if not _is_assignment(token)), len(operation))


def _executable_of(operation: list[str]) -> Optional[str]:
    """The segment's program, with any path and `VAR=value` prefix stripped."""
    for token in operation:
        if _is_assignment(token):
            continue
        return token.rsplit('/', 1)[-1]
    return None


def _verb_of(token: str) -> Optional[str]:
    """The verb *token* denotes, matching on its leading word for hyphenated ops."""
    for candidate in (token, token.split('-', 1)[0]):
        if candidate in WRITE_VERBS or candidate in READ_ONLY_VERBS:
            return candidate
    return None


def _find_verb(operation: list[str]) -> tuple[Optional[str], int]:
    """The first positional that is a known verb, plus its index.

    A service or group name can itself be a read verb (`aws logs`, `az search`),
    so this verb says what the command *looks* like but cannot clear it of being
    a write -- that is `_find_write_verb`'s job.
    """
    for i, token in enumerate(operation):
        verb = _verb_of(token)
        if verb:
            return verb, i
    return None, len(operation)


def _find_write_verb(operation: list[str], executable: Optional[str],
                     verb_index: int) -> Optional[str]:
    """The first write verb anywhere in the operation, or None.

    Stopping at the first verb missed every mutation whose *service* is spelled
    like a read verb (`aws logs delete-log-group`, `gcloud config set`), so all
    positionals are scanned. kubectl is exempt because its operands are
    positional names (`kubectl logs update-cache-xxx`); an absent CLI gets the
    full scan and over-blocks, which is the safe direction.
    """
    if executable in OPERAND_POSITIONAL_CLIS:
        # A subcommand group's operation runs one token longer, so the relaxed
        # scan has to reach it (`kubectl config` vs `config delete-context`).
        end = verb_index + 1
        if verb_index < len(operation) and operation[verb_index] in SUBCOMMAND_GROUPS:
            end += 1
        scanned = operation[:end]
    # Unknown CLI: scan everything, which over-blocks rather than under-blocks.
    else:
        scanned = operation
    for token in scanned:
        if _verb_of(token) in WRITE_VERBS:
            return token
    return None


def _credential_words_of(operation: list[str], verb_index: int) -> set[str]:
    """Words the credential rules are matched against, for one segment.

    Matched two ways, so `az storage account keys list` and
    `aws sts get-session-token` are caught while a pod named `api-key-service`
    is not.
    """
    # Any positional that *is* a credential word once kubectl's resource syntax
    # is peeled off, so `secret,pods` / `secret/my-tls` / `secrets.v1` all match.
    # Hyphens are deliberately not split here: that would make every `*-key-*`
    # resource name a credential read.
    found = {
        w for t in operation for w in _RESOURCE_SEP.split(t)
        if w in CREDENTIAL_WORDS
    }

    # Plus the components of hyphenated tokens inside the operation path. That
    # path ends at the last positional that is *exactly* a verb, since a service
    # can precede the operation (`az search admin-key show`); trailing resource
    # names sit past it and are left out.
    exact_verbs = [
        i for i, t in enumerate(operation)
        if t in WRITE_VERBS or t in READ_ONLY_VERBS
    ]
    path_end = max([verb_index, *exact_verbs])
    for token in operation[:path_end + 1]:
        found.update(_split_words(token))
    return found


def _command_group_index(operation: list[str], executable: Optional[str]) -> Optional[int]:
    """Where in *operation* a command group of *executable* is named, or None.

    Only the first word after the CLI and its release track is a group name.
    Further along, the same word is an operation (`gcloud scheduler jobs run`).
    """
    groups = COMMAND_GROUPS.get(executable)
    if not groups:
        return None
    index = _first_word_index(operation)
    return index if index < len(operation) and operation[index] in groups else None


def _group_is_in_plain_sight(tokens: list[str], positionals: list[tuple[int, str]],
                            executable: str, group_index: int) -> bool:
    """Whether nothing between the CLI and its command group could have hidden a word.

    An option the scan does not know takes the next word as its value. If that
    word was a group of its own (`gcloud --some-switch workflows run x`), what
    is left reads as `gcloud run x`, and a write is judged as a Cloud Run read.
    So ahead of the group only what the scan understands is accepted: a
    release track, `--option=value`, switches known to take no value, and
    options known to take one.
    """
    valueless = VALUELESS_FLAGS | CLI_VALUELESS_FLAGS.get(executable, frozenset())
    takes_value = CLI_VALUE_OPTIONS.get(executable, frozenset())
    operation = [token for _, token in positionals]
    start = positionals[_program_index(operation)][0] + 1
    is_value = False
    for token in tokens[start:positionals[group_index][0]]:
        lowered = token.lower()
        if is_value:
            is_value = False
        elif lowered in takes_value:
            is_value = True
        elif not (lowered in RELEASE_TRACKS or (token.startswith('-') and ('=' in token or lowered in valueless))):
            return False
    return True


def _first_word_index(operation) -> int:
    """Index of the first word after the program and its release track."""
    index = _program_index(operation) + 1
    while index < len(operation) and operation[index] in RELEASE_TRACKS:
        index += 1
    return index


def _hidden_group(tokens: list[str], positionals: list[tuple[int, str]],
                  executable: Optional[str]) -> Optional[str]:
    """A command group's name that an option ahead of it took as its value, or None.

    `gcloud --log-http run jobs execute x` would otherwise be judged as
    `gcloud jobs execute x`, with nothing left to say it is Cloud Run. The same
    goes for an option after the release track (`gcloud beta --log-http run`).
    """
    groups = COMMAND_GROUPS.get(executable)
    operation = [token for _, token in positionals]
    program, first_word = _program_index(operation), _first_word_index(operation)
    if not groups or program >= len(positionals):
        return None
    end = positionals[first_word][0] if first_word < len(positionals) else len(tokens)
    takes_value = CLI_VALUE_OPTIONS.get(executable, frozenset())
    is_value = False
    for token in tokens[positionals[program][0] + 1:end]:
        # The value of an option known to take one is a value and nothing
        # else: `gcloud --configuration run compute instances list` uses a
        # configuration called run.
        if not is_value and token.lower() in groups:
            return token.lower()
        is_value = not is_value and token.lower() in takes_value
    return None


def _group_action_rejection(tokens: list[str], positionals: list[tuple[int, str]],
                            group_index: int, name: str, actions: frozenset) -> str:
    """Why the word after a group is not one of its read actions, or ''."""
    if group_index + 1 >= len(positionals):
        return "'%s' needs an operation after it" % name
    at, action = positionals[group_index + 1]
    if any(token.startswith('-') for token in tokens[positionals[group_index][0] + 1:at]):
        return ("it puts an option between '%s' and the operation, where the "
                "option can hide the operation; put options last" % name)
    if action not in actions:
        return "'%s' is not part of a read-only '%s' command" % (action, name)
    return ''


def _group_rejection(tokens: list[str], positionals: list[tuple[int, str]], executable: str,
                     group_index: int, verb: Optional[str], verb_index: int) -> str:
    """Why a command inside a command group is not one of its reads, or ''.

    A command with no verb at all is left to the default deny.
    """
    operation = [token for _, token in positionals]
    group = operation[group_index]
    name = '%s %s' % (executable, group)
    actions = GROUP_READ_ACTIONS.get((executable, group))
    if actions is not None:
        return _group_action_rejection(tokens, positionals, group_index, name, actions)
    if verb is None:
        return ''
    for word in operation[group_index + 1:verb_index]:
        if word not in COMMAND_GROUPS[executable][group]:
            return "'%s' is not part of a read-only '%s' command" % (word, name)
    # An option here takes the next word as its value, and that word can be the
    # real operation: `run services --async delete get-svc` reads as `get-svc`.
    between = tokens[positionals[group_index][0] + 1:positionals[verb_index][0]]
    if any(token.startswith('-') for token in between):
        return ("it puts an option between '%s' and the operation, where the "
                "option can hide the operation; put options last" % name)
    if verb == 'logs' and operation[verb_index + 1:verb_index + 2] != ['read']:
        return "only 'logs read' reads logs and returns; anything else under 'logs' is not a read"
    return ''


def _judged_inside_group(operation: list[str], executable: str, group_index: int) -> list[str]:
    """The operation as the verb scans should see it inside a command group.

    The group's name is no verb, and neither is a subgroup that leads with one
    (`gcloud deploy deploy-policies list`). After a group whose next word is
    the whole operation, the rest are resource names, and `deploy` is the
    short name of a Deployment (`kubectl rollout history deploy api`).
    """
    judged = list(operation)
    group = operation[group_index]
    judged[group_index] = ''
    if (executable, group) in GROUP_READ_ACTIONS:
        return judged[:group_index + 2]
    index = group_index + 1
    while index < len(judged) and judged[index] in COMMAND_GROUPS[executable][group]:
        judged[index] = ''
        index += 1
    return judged


def analyze_segment(tokens: list[str]) -> SegmentFacts:
    """Reduce one shell segment to the facts the deny rules need."""
    positionals = _positionals(tokens)
    operation = [token for _, token in positionals]
    executable = _executable_of(operation)
    group_index = _command_group_index(operation, executable)
    # The group's name is not a verb here. Blanked rather than removed, so
    # every index into the operation still means the same token.
    judged = list(operation)
    if group_index is not None:
        judged = _judged_inside_group(operation, executable, group_index)
    verb, verb_index = _find_verb(judged)
    hidden = _hidden_group(tokens, positionals, executable)
    if group_index is not None and not _group_is_in_plain_sight(tokens, positionals, executable, group_index):
        group_rejection = ("an option ahead of '%s %s' may take the word after it as a value, which "
                           "hides what the command runs; put options last" % (executable, operation[group_index]))
    elif group_index is not None:
        group_rejection = _group_rejection(tokens, positionals, executable, group_index, verb, verb_index)
    elif hidden:
        group_rejection = ("an option ahead of '%s' takes it as a value, which hides what the "
                           "command runs; put options last" % hidden)
    else:
        group_rejection = ''
    listed_read, listed_rejection = _listed_read(tokens, positionals)
    if group_index is not None and (executable, operation[group_index]) in GROUP_READ_ACTIONS:
        # The word after the group is the whole operation: it is a read when
        # it is one of the group's read actions (`history` is no read verb),
        # and what follows it is a resource name, not part of the operation.
        listed_read = not group_rejection
        verb_index = min(verb_index, group_index + 1)
    return SegmentFacts(
        executable=executable,
        verb=verb,
        write_verb=_find_write_verb(judged, executable, verb_index),
        operation=tuple(operation),
        words=frozenset(w for token in operation for w in _split_words(token)),
        credential_words=frozenset(_credential_words_of(operation, verb_index)),
        group_rejection=group_rejection or listed_rejection,
        listed_read=listed_read,
    )


def _listed_read(tokens: list[str], positionals: list[tuple[int, str]]) -> tuple[bool, str]:
    """Whether the command is one of READ_OPERATIONS, and why not when it only looks like one.

    The words must be next to each other in the command as typed. With an
    option among them, the option may have taken the real operation as its
    value: `gsutil -m rm cat` runs `rm`, and only `gsutil cat` is left to judge.
    """
    operation = [token for _, token in positionals]
    start = _program_index(operation)
    if start >= len(operation):
        return False, ''
    anchored = (operation[start].rsplit('/', 1)[-1],) + tuple(operation[start + 1:])
    for read in READ_OPERATIONS:
        if anchored[:len(read)] != read:
            continue
        # `cluster-info dump` copies every pod's logs, to files if asked. After a
        # switch, `dump` looks like the switch's value, so every token counts.
        if read[-1] == 'cluster-info' and (len(anchored) > len(read) or 'dump' in tokens):
            return False, ''
        indexes = [index for index, _ in positionals[start:start + len(read)]]
        if all(b == a + 1 for a, b in zip(indexes, indexes[1:])):
            return True, ''
        return False, ("it puts an option ahead of '%s', where the option can hide the "
                       "operation; put options last" % read[-1])
    return False, ''


def _is_kubeconfig_fetch(operation: tuple) -> bool:
    """Whether the operation is exactly a managed-Kubernetes kubeconfig fetch.

    Anchored to the leading positionals in order, so credential words elsewhere
    in the command cannot unlock the exemption.
    """
    return any(
        operation[:len(combo)] == combo for combo in CREDENTIAL_WORD_EXEMPT
    )


def _is_credential_read(facts: list, flag_names: set) -> bool:
    """Whether the command hands back credentials, keys, secrets or tokens."""
    # Options that dump secrets gate the whole command.
    if flag_names & CREDENTIAL_FLAGS:
        return True

    # A credential word in any segment blocks, unless *that* segment is exactly a
    # kubeconfig fetch. Checked per segment so one exempt segment can't clear a
    # credential read sitting in another.
    for f in facts:
        if f.credential_words & CREDENTIAL_WORDS and not _is_kubeconfig_fetch(f.operation):
            return True

    all_words = set().union(*(f.words for f in facts))
    return any(
        all(part in all_words for part in combo) for combo in CREDENTIAL_READS
    )


# `--dry-run` only makes an unknown operation safe when it actually skips
# execution. kubectl's `--dry-run=none` performs the real mutation, and
# `=false` is the same trap, so the value is checked rather than dropped.
_DRY_RUN_SKIPS_EXECUTION = frozenset({'client', 'server', 'true'})


def _is_real_dry_run(segments: list) -> bool:
    """Whether every segment carries a `--dry-run` that genuinely skips writes."""
    found = False
    for tokens in segments:
        for token in tokens:
            name, _, value = token.partition('=')
            if name.lower() != '--dry-run':
                continue
            # `--dry-run=none` / `=false` execute for real.
            if value and value.lower() not in _DRY_RUN_SKIPS_EXECUTION:
                return False
            found = True
    return found


def _credential_rejection(facts: list, flag_names: set) -> str:
    """Why the command hands back credentials, or '' when it does not.

    Deliberately interpolates nothing: this reason reaches a log line, and
    feeding the credential vocabulary into one trips CodeQL's clear-text-logging
    rule for no gain, since the agent can already see its own command.
    """
    if flag_names & CREDENTIAL_FLAGS:
        return 'it passes an option that returns decrypted secrets'

    for f in facts:
        if f.credential_words & CREDENTIAL_WORDS and not _is_kubeconfig_fetch(f.operation):
            return 'it returns a credential, key, secret or token'

    if _is_credential_read(facts, flag_names):
        return 'it returns usable credentials'
    return ''


def _write_rejection(facts: list) -> str:
    """Why a write verb blocks the command, or '' when none is present."""
    for f in facts:
        if not f.write_verb:
            continue
        # Name the leading word too. Shape cannot tell a real `delete-log-group`
        # from a resource named `delete-me-vm`, so this is what makes a misparse
        # self-evident instead of looking like a genuine delete.
        verb = _verb_of(f.write_verb)
        if verb == f.write_verb:
            return "'%s' is a write operation" % f.write_verb
        return ("'%s' is a write operation (it leads with '%s')"
                % (f.write_verb, verb))
    return ''


def _pipeline_rejection(facts: list) -> str:
    """Why the command's shape blocks it: a wrapper, or a non-filter downstream."""
    # A wrapper's argument is the command that really runs, so what was
    # classified above is not what executes.
    if facts[0].executable in COMMAND_WRAPPERS:
        return ("'%s' runs another command, so what would actually execute "
                "cannot be checked" % facts[0].executable)

    for f in facts[1:]:
        if f.executable not in DOWNSTREAM_FILTERS:
            return ("its output is piped into '%s', which is not a text filter"
                    % (f.executable or '?'))
    return ''


# Host diagnostics the cloud verb list doesn't know. A write verb anywhere in
# the remote command, or a redirect, still refuses them.
SHELL_READ_PROGRAMS = frozenset({
    'cat', 'head', 'tail', 'less', 'more', 'grep', 'egrep', 'fgrep', 'rg',
    'df', 'du', 'free', 'ps', 'top', 'htop', 'uptime', 'w', 'who', 'whoami',
    'hostname', 'uname', 'id', 'date', 'journalctl', 'dmesg', 'ls', 'wc',
    'sort', 'uniq', 'cut', 'tr', 'stat', 'file', 'ss', 'netstat', 'lsof',
    'ping', 'dig', 'nslookup', 'vmstat', 'iostat', 'mpstat', 'sar',
    'lsblk', 'lscpu', 'lsmem', 'nproc', 'ip',
    'last', 'lastlog', 'echo', 'printf',
})

# `docker pull` has no write verb, so the binary itself is not a read.
# Only the inspection subcommands are.
_CONTAINER_CLIS = frozenset({'docker', 'podman', 'crictl'})
_CONTAINER_READS = frozenset({
    'ps', 'logs', 'inspect', 'images', 'top', 'stats', 'version', 'info',
    'port', 'diff', 'history',
})

# A binary in SHELL_READ_PROGRAMS can still mutate through a flag or a
# positional (`journalctl --vacuum-time`, `ip route del`, `date -s`).
_SHELL_MUTATING_EXACT = {
    # GNU hostname -F / --file writes the hostname from a file.
    'hostname': frozenset({'-F', '--file'}),
    'journalctl': frozenset({'--rotate', '--flush', '--sync', '--relinquish'}),
    'dmesg': frozenset({'-c', '--clear', '--read-clear', '-n', '--console'}),
    'date': frozenset({'-s', '--set'}),
    'sort': frozenset({'-o', '--output', '--compress-program'}),
    'sar': frozenset({'-o'}),
    'rg': frozenset({'--pre'}),
    # `-K` is the short form the man page documents. `-k` stays for the old spelling.
    'ss': frozenset({'-k', '-K', '--kill'}),
    'less': frozenset({'-o', '--log-file'}),
}
# `--vacuum` also covers `--vacuum-time` / `--vacuum-size` / `--vacuum-files`.
_SHELL_MUTATING_PREFIX = {
    'journalctl': ('--vacuum',),
}
# The characters after these short options are a value, not more flags.
# `date -Iseconds` prints a timestamp. The `s` is not `date -s`.
_SHELL_ATTACHED_VALUE = {
    'date': frozenset({'-I'}),
}
# `del` / `change` / `append` are not write verbs, but they change routes.
_IP_WRITE_ACTIONS = frozenset({
    'del', 'delete', 'change', 'append', 'replace', 'save',
})

# These ssh options run local code, forward ports, or write a file. `-o` is
# not in the set: its keys are allow-listed instead.
_SSH_UNSAFE_VALUE_FLAGS = frozenset({
    '-D', '-E', '-F', '-I', '-L', '-O', '-R', '-S', '-w',
})
_SSH_SAFE_OPTION_KEYS = frozenset({
    'batchmode', 'stricthostkeychecking', 'userknownhostsfile', 'connecttimeout',
    'connectionattempts', 'serveraliveinterval', 'serveralivecountmax', 'loglevel',
    'port', 'user', 'identityfile', 'identitiesonly', 'preferredauthentications',
})
_SSH_UNSAFE_OPTION = (
    'it passes an ssh option that can run local code, forward ports or write files'
)
# ProxyCommand is a local shell. These characters run or redirect before ssh connects.
_NESTED_SHELL_SYNTAX = re.compile(r'[$`\\;&|<>(){}*?\[\]!#\n\r]')

# ssh options that consume the next argv token. Anything else starting with
# '-' is a boolean switch (`-n`, `-tt`).
_SSH_VALUE_FLAGS = frozenset({
    '-B', '-b', '-c', '-D', '-E', '-e', '-F', '-I', '-i', '-J', '-L', '-l',
    '-m', '-O', '-o', '-p', '-Q', '-R', '-S', '-W', '-w',
})
_SUDO_VALUE_FLAGS = frozenset({
    '-u', '-g', '-C', '-p', '-r', '-t', '-h', '-T',
})
# `sh -c` is the command that runs. The shell binary itself is not a read.
_SHELLS = frozenset({'sh', 'bash', 'dash', 'ksh', 'zsh', 'ash'})
# One hop of `user@host`, `host`, `host:22`, or a bracketed IPv6. A comma
# separates hops. Anything else (`$(id)`, spaces, quotes) is a local shell.
_JUMP_HOP = re.compile(
    r'^(?:[A-Za-z0-9._-]+@)?(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?$'
)


def _is_assignment(token: str) -> bool:
    """Whether *token* is a leading `VAR=value`, which is not the command."""
    return '=' in token and not token.startswith('/') and not token.startswith('-')


def _ssh_flag_kind(token: str) -> str:
    """'separate' when the next token is the value, 'glued' when it's attached."""
    if token in _SSH_VALUE_FLAGS:
        return 'separate'
    if len(token) > 2 and token[:2] in _SSH_VALUE_FLAGS:
        return 'glued'
    return ''


def _is_ambiguous_ssh_bundle(token: str) -> bool:
    """`-vo`: a value flag hidden behind a boolean letter shifts the destination."""
    return (
        len(token) > 2
        and token[0] == '-'
        and token[1] != '-'
        and ('-' + token[1]) not in _SSH_VALUE_FLAGS
        and any(('-' + char) in _SSH_VALUE_FLAGS for char in token[2:])
    )


def _ssh_o_rejection(value: str, depth: int) -> str:
    """Why an `-o` value is unsafe, or '' when the key is on the allow list.

    `ProxyCommand` is the jump-host rewrite. It is allowed only when the value
    is itself `ssh ... -W`, checked with the same option rules.
    """
    parts = re.split(r'[=\s]+', value.strip(), maxsplit=1)
    key = parts[0].lower()
    nested = parts[1] if len(parts) > 1 else ''
    # The value is not parsed as a shell except for ProxyCommand, and that one is.
    if _NESTED_SHELL_SYNTAX.search(nested):
        return _SSH_UNSAFE_OPTION
    if key == 'proxycommand':
        try:
            nested_tokens = shlex.split(nested)
        except ValueError:
            return _SSH_UNSAFE_OPTION
        if _ssh_invocation_rejection(nested_tokens, depth + 1, jump_forward=True):
            return _SSH_UNSAFE_OPTION
        return ''
    if key not in _SSH_SAFE_OPTION_KEYS:
        return _SSH_UNSAFE_OPTION
    return ''


def _shell_flag_mutates(executable: str, flag: str) -> bool:
    """Whether *flag* makes an otherwise read-only host tool write or exec."""
    exact = _SHELL_MUTATING_EXACT.get(executable, ())
    prefixes = _SHELL_MUTATING_PREFIX.get(executable, ())
    if flag in exact or any(flag == p or flag.startswith(p + '-') for p in prefixes):
        return True
    attached = _SHELL_ATTACHED_VALUE.get(executable, ())
    # `date -Iseconds` is one option plus a format, not a bundle that contains `-s`.
    if any(flag == prefix or flag.startswith(prefix) for prefix in attached):
        return False
    # `sort -ofile` glues the path on. `sort -uo` hides the letter in a bundle.
    if flag.startswith('-') and not flag.startswith('--'):
        letters = flag[1:]
        return any(len(pattern) == 2 and pattern[1] in letters for pattern in exact)
    return False


def _unwrap_sudo(command: str) -> str:
    """Drop one leading sudo/doas so the remote verb is what actually runs.

    `sudo journalctl` is a read. `sudo reboot` is a write. A bare `sudo -i`
    opens a shell and stays refused.
    """
    # Re-joining quotes `;`, `|` and `$(`, so the remote shell would still
    # run them while this check saw one literal command.
    if any(c in command for c in _CONTROL_CHARS + '\r\n'):
        return command
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if not argv or argv[0] not in ('sudo', 'doas'):
        return command
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == '--':
            return shlex.join(argv[i + 1:])
        if tok in _SUDO_VALUE_FLAGS:
            i += 2
            continue
        # Boolean sudo switches (`-n`, `-E`). `-i` with nothing after it is a login shell.
        if tok.startswith('-'):
            i += 1
            continue
        return shlex.join(argv[i:])
    return ''


def jump_target_is_host(spec: str) -> bool:
    """True when every `-J` hop is only a user, host, and port."""
    hops = [hop for hop in spec.split(',') if hop]
    return bool(hops) and all(_JUMP_HOP.match(hop) for hop in hops)


def _segment_mutates(tokens: list[str]) -> bool:
    """Whether a host tool writes through a flag or a positional, not a verb."""
    fact = analyze_segment(tokens)
    exe = fact.executable or ''
    flags = [
        (t.split('=', 1)[0].lower() if t.startswith('--') else t.split('=', 1)[0])
        for t in tokens if t.startswith('-')
    ]
    if any(_shell_flag_mutates(exe, flag) for flag in flags):
        return True
    # `hostname` with a name renames the host. A bare `hostname` only prints it.
    if exe == 'hostname' and len(fact.operation) > 1:
        return True
    # `uniq in out` writes the second file. One operand is a read.
    if exe == 'uniq' and len(fact.operation) > 2:
        return True
    # `ip route del` is not a write verb. Any mutating action blocks.
    if exe == 'ip' and any(tok in _IP_WRITE_ACTIONS for tok in fact.operation[1:]):
        return True
    return False


def _shell_c_script(tokens: list[str]) -> Optional[str]:
    """The script of `sh -c`, or None when this segment is not a shell.

    An empty string means the shell runs something this check cannot see
    (`sh script.sh`, or `-c` with no script).
    """
    i = 0
    while i < len(tokens) and _is_assignment(tokens[i]):
        i += 1
    if i >= len(tokens):
        return None
    exe = tokens[i].rsplit('/', 1)[-1].lower()
    if exe not in _SHELLS:
        return None
    i += 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ('-c', '--command'):
            return tokens[i + 1] if i + 1 < len(tokens) else ''
        # `-lc` is login plus -c. A glued `-cCMD` keeps the script on this token.
        if tok.startswith('-') and not tok.startswith('--') and 'c' in tok[1:]:
            glued = tok.split('c', 1)[1]
            return glued if glued else (tokens[i + 1] if i + 1 < len(tokens) else '')
        if tok.startswith('-'):
            i += 1
            continue
        return ''
    return ''


def _is_shell_diagnostic(command: str) -> bool:
    """Whether every program in *command* only reads."""
    segments, _reason = _split_segments_or_reason(command)
    if not segments:
        return False
    facts = [analyze_segment(seg) for seg in segments]
    if any(f.write_verb for f in facts):
        return False
    if facts[0].executable in COMMAND_WRAPPERS:
        return False
    if any(f.executable not in DOWNSTREAM_FILTERS for f in facts[1:]):
        return False
    # Container CLIs mutate with subcommands that are not write verbs (`pull`).
    if facts[0].executable in _CONTAINER_CLIS:
        op = facts[0].operation
        return len(op) >= 2 and op[1] in _CONTAINER_READS
    for seg, fact in zip(segments, facts):
        exe = fact.executable or ''
        # Short options stay cased: `hostname -F` writes, `hostname -f` only prints.
        flags = [
            (t.split('=', 1)[0].lower() if t.startswith('--') else t.split('=', 1)[0])
            for t in seg if t.startswith('-')
        ]
        # `journalctl --vacuum-time` and `sort -o out` are writes with no write verb.
        if any(_shell_flag_mutates(exe, flag) for flag in flags):
            return False
        # `hostname` with a name renames the host. A bare `hostname` only prints it.
        if exe == 'hostname' and len(fact.operation) > 1:
            return False
        # `uniq in out` writes the second file. One operand is a read.
        if exe == 'uniq' and len(fact.operation) > 2:
            return False
        # `ip route del` is not a write verb. Any mutating action blocks.
        if exe == 'ip' and any(tok in _IP_WRITE_ACTIONS for tok in fact.operation[1:]):
            return False
    return facts[0].executable in SHELL_READ_PROGRAMS


def _one_segment_rejection(tokens: list[str], depth: int) -> str:
    """Why this one segment isn't a read, or '' when it is."""
    one = shlex.join(tokens)
    reason = describe_rejection(one, _ssh_depth=depth)
    # A recognised read verb used to clear the rest of the line. `sort -o`
    # is still a write, and it has no write verb for that check to see.
    if _segment_mutates(tokens):
        return reason or 'it does not run a read-only remote command'
    if not reason:
        return ''
    fact = analyze_segment(tokens)
    # Host tools and text filters have no cloud verb. Mutating flags already returned.
    if reason == 'no recognised read verb was found in it' and (
        _is_shell_diagnostic(one) or fact.executable in DOWNSTREAM_FILTERS
    ):
        return ''
    return reason


def _remote_command_rejection(remote: str, depth: int, shell_depth: int = 0) -> str:
    """Why a command run on the far side of ssh isn't a read."""
    # A nested `sh -c` can hide another `sh -c`. Stop rather than recurse forever.
    if shell_depth > 4:
        return 'it does not run a read-only remote command'
    segments, parse_reason = _split_segments_or_reason(remote)
    if not segments:
        return parse_reason
    for seg in segments:
        script = _shell_c_script(seg)
        # The script is what runs. The shell binary itself is not a read verb.
        if script is not None:
            if not script.strip():
                return 'it does not run a read-only remote command'
            reason = _remote_command_rejection(script, depth, shell_depth + 1)
            if reason:
                return reason
            continue
        reason = _one_segment_rejection(seg, depth)
        if reason:
            return reason
    return ''


def _ssh_invocation_rejection(
    tokens: list[str], depth: int, *, jump_forward: bool,
) -> str:
    """Why this ssh argv isn't allowed, or '' when it is.

    *jump_forward* allows `ssh -W` (the jump rewrite) and rejects a remote
    command. Otherwise `-W` is a tunnel and the remote command must be a read.
    """
    # A ProxyCommand that nests another ProxyCommand is how a local command hides.
    if depth >= 2:
        return _SSH_UNSAFE_OPTION

    i = 0
    while i < len(tokens) and _is_assignment(tokens[i]):
        i += 1
    if i >= len(tokens) or tokens[i].rsplit('/', 1)[-1].lower() != 'ssh':
        return 'no recognised read verb was found in it'
    i += 1

    tunnel = False
    saw_forward = False
    saw_destination = False
    remote_argv: list[str] = []
    while i < len(tokens):
        tok = tokens[i]
        # `--` ends ssh's own options; the rest is the remote command.
        if tok == '--':
            remote_argv = tokens[i + 1:]
            break
        kind = _ssh_flag_kind(tok)
        # `-vo` hides a value flag behind a boolean letter, so the next token
        # would be read as the destination instead of the option value.
        if _is_ambiguous_ssh_bundle(tok) or tok[:2] in _SSH_UNSAFE_VALUE_FLAGS:
            return _SSH_UNSAFE_OPTION
        # `-N` / `-s` never run a diagnostic. `-W` is a tunnel on the outer
        # ssh and the stdio forward inside a jump ProxyCommand.
        if tok in ('-N', '-s') or (kind == 'glued' and tok[:2] == '-s'):
            tunnel = True
        if tok == '-W' or tok[:2] == '-W':
            forward_value = tokens[i + 1] if kind == 'separate' and i + 1 < len(tokens) else tok[2:]
            if any(c in forward_value for c in _CONTROL_CHARS):
                return _SSH_UNSAFE_OPTION
            if jump_forward:
                saw_forward = True
            else:
                tunnel = True
        if kind == 'separate':
            if i + 1 >= len(tokens):
                return 'no recognised read verb was found in it'
            if tok == '-o':
                reason = _ssh_o_rejection(tokens[i + 1], depth)
                if reason:
                    return reason
            # `-J` is copied into a shell-parsed ProxyCommand. Only a host is safe.
            if tok == '-J' and not jump_target_is_host(tokens[i + 1]):
                return _SSH_UNSAFE_OPTION
            i += 2
            continue
        if kind == 'glued':
            if tok[:2] == '-o':
                reason = _ssh_o_rejection(tok[2:], depth)
                if reason:
                    return reason
            if tok[:2] == '-J' and not jump_target_is_host(tok[2:]):
                return _SSH_UNSAFE_OPTION
            i += 1
            continue
        if tok.startswith('-') and tok != '-':
            i += 1
            continue
        # First non-option is the destination. The jump rewrite puts `-p` after
        # it, so keep scanning options; a second positional is a remote command.
        if jump_forward and saw_destination:
            return _SSH_UNSAFE_OPTION
        if jump_forward:
            # `$(id>/tmp/x)` is one token, and ProxyCommand runs it in a local shell.
            if not jump_target_is_host(tok):
                return _SSH_UNSAFE_OPTION
            saw_destination = True
            i += 1
            continue
        # The local shell expands this token before ssh starts. Only a host is safe.
        if not jump_target_is_host(tok):
            return _SSH_UNSAFE_OPTION
        remote_argv = tokens[i + 1:]
        saw_destination = True
        break
    else:
        remote_argv = []

    if jump_forward:
        # A jump ProxyCommand is `ssh -W %h:%p bastion`, not a remote shell.
        if not saw_forward or not saw_destination or tunnel or remote_argv:
            return _SSH_UNSAFE_OPTION
        return ''

    if tunnel:
        return 'it does not run a read-only remote command'
    if not saw_destination or not remote_argv:
        return 'it opens an interactive shell'

    # ssh joins the remote argv and hands it to the remote shell. A quoted
    # pipeline (`ssh host "df | grep x"`) is one argv token and must be
    # re-parsed as a shell command, not as a single literal.
    remote = _unwrap_sudo(' '.join(remote_argv))
    if not remote.strip():
        return 'it opens an interactive shell'

    # The outer `-i` is already gone. A key path here is the remote command
    # reading it (`sort -i ~/.ssh/id_rsa`), not Aurora authenticating.
    from utils.security.signature_match import ssh_key_material_exposed
    if ssh_key_material_exposed(remote, allow_identity_option=False):
        return 'it returns a credential, key, secret or token'

    # Every program in the remote command has to be a read, including a
    # write that follows a recognised read verb and a script inside `sh -c`.
    return _remote_command_rejection(remote, depth + 1)


def _ssh_remote_rejection(tokens: list[str], depth: int) -> str:
    """Why an ssh invocation isn't a read, or '' when the remote command is."""
    return _ssh_invocation_rejection(tokens, depth, jump_forward=False)


def _runs_vercel(segment: list[str]) -> bool:
    """Whether *segment* starts the Vercel CLI, however it is spelled: behind
    `NAME=value` words, by path, or in another case."""
    for token in segment:
        if re.fullmatch(r'[A-Za-z_]\w*=.*', token, re.DOTALL):
            continue
        return token.rsplit('/', 1)[-1].lower() in vercel_cli_grammar.EXECUTABLES
    return False


def _vercel_rejection(segments: list[list[str]]) -> str:
    """Why a Vercel CLI command isn't a read, or '' when it is.

    The verb scan cannot judge it: `metrics` and `inspect` are not read verbs,
    and `vercel logs --token x` or `vercel alerts mute` would pass as reads.
    The CLI's own grammar decides, and nothing may be chained to the command.
    """
    if len(segments) > 1:
        return 'a Vercel command must be run alone, not chained or piped'
    if segments[0][0] not in vercel_cli_grammar.EXECUTABLES:
        return "a Vercel command must start with plain 'vercel', with no path or variable before it"
    if any('$' in token or '`' in token for token in segments[0]):
        return "it contains '$' or a backtick, which a shell would expand"
    return vercel_cli_grammar.rejection(segments[0])


def describe_rejection(command: str, _ssh_depth: int = 0) -> str:
    """Why *command* is not read-only, as a clause, or '' when it is read-only.

    The agent sees this in the blocked tool's error, so it says which token
    caused the refusal: 'modifies infrastructure' alone is not enough to repair
    a command with.
    """
    segments, parse_reason = _split_segments_or_reason(command)
    if not segments:
        return parse_reason
    if any(_runs_vercel(segment) for segment in segments):
        return _vercel_rejection(segments)
    return _segments_rejection(segments, _ssh_depth)


def _ssh_segments_rejection(segments: list[list[str]], facts: list, _ssh_depth: int) -> str:
    """Why an ssh command and what is piped from it is not a read, or ''."""
    if _ssh_depth >= 2:
        return 'no recognised read verb was found in it'
    chain = _pipeline_rejection(facts)
    if chain:
        return chain
    # `sort` is a text filter, and `sort -o` still writes a local file.
    for seg in segments[1:]:
        reason = _one_segment_rejection(seg, _ssh_depth)
        if reason:
            return reason
    return _ssh_remote_rejection(segments[0], _ssh_depth)


# `--kubeconfig` is how the OVH skill names its cluster. Skipping the TLS check
# leaves the address as it was.
_ASK_KUBECTL_FLAGS = target_flags.KUBECTL_FLAGS - {'--kubeconfig', '--insecure-skip-tls-verify'}

# Variables a read may set for itself. Others can move the endpoint, the proxy,
# the identity or the program (AWS_ENDPOINT_URL, HTTPS_PROXY, CLOUDSDK_API_ENDPOINT_OVERRIDES_*, PATH).
_READ_VARIABLES = frozenset({
    'LANG', 'LC_ALL', 'TZ', 'NO_COLOR', 'KUBECONFIG',
    'AWS_PAGER', 'AWS_PROFILE', 'AWS_REGION', 'AWS_DEFAULT_REGION',
    'CLOUDSDK_CORE_PROJECT', 'CLOUDSDK_COMPUTE_REGION', 'CLOUDSDK_COMPUTE_ZONE',
})


def _redirects(word: str, cli: Optional[str], words: list[str]) -> bool:
    """Whether *word*, one of *words*, is an option of *cli* that moves its endpoint or identity."""
    flag = word.partition('=')[0]
    if flag in target_flags.CLOUD_FLAGS or target_flags.shortened_target_flag(flag, cli or ''):
        return True
    if cli in target_flags.KUBECTL_CLIS and flag.replace('_', '-') in _ASK_KUBECTL_FLAGS:
        return True  # kubectl reads `_` in an option's name as `-`
    if cli == 'bq':
        # bq reads -api as --api.
        return '--' + flag.lstrip('-') in target_flags.BQ_FLAGS and flag.startswith('-')
    if cli == 'helm':
        # --kube-context picks a cluster by name, as kubectl's --context does.
        return flag.startswith(target_flags.HELM_PREFIX) and flag != '--kube-context'
    # cloud_exec adds gsutil's `-i` after this check, so one seen here is the caller's.
    return bool(target_flags.refused_shorthand(word, *target_flags.shorthands(cli or '', words)))


def _redirect_rejection(tokens: list[str], facts) -> str:
    """Why this read could send Aurora's credentials elsewhere, or ''."""
    for token in tokens:
        if not _is_assignment(token):
            break
        if token.split('=', 1)[0] not in _READ_VARIABLES:
            return 'it sets a variable that can change where the command connects or who it acts as'
    # The cluster agent splits on whitespace and ignores quotes, so an option
    # inside a quoted word is an option to it.
    words = tokens + [part.strip('"\'') for token in tokens if len(token.split()) > 1 for part in token.split()]
    if any(_redirects(word, facts.executable, words) for word in words):
        return ('it passes an option that changes where the command connects or who it acts '
                'as (such as --server, --as or --endpoint-url)')
    if facts.executable in target_flags.KUBECTL_CLIS:
        # `get --raw` can read any API path, Secrets included.
        from services.laptop.readonly import _kubectl_raw_rejection
        return _kubectl_raw_rejection(words, facts.verb) or ''
    return ''


def _segments_rejection(segments: list[list[str]], _ssh_depth: int) -> str:
    """`describe_rejection` for a command already split into its segments."""
    facts = [analyze_segment(seg) for seg in segments]

    # ssh has no read verb of its own. The remote command is what runs, and the
    # destination must not be scanned (`ssh update.example` is a hostname).
    if facts[0].executable == 'ssh':
        return _ssh_segments_rejection(segments, facts, _ssh_depth)

    # `oci` puts its action last and names services after read verbs, so the
    # verb scan below misreads it. It has its own grammar; what follows a pipe
    # is held to the same rules as for any other command.
    if facts[0].executable == 'oci':
        from utils.security.oci_cli_grammar import oci_read_rejection
        return (_pipeline_rejection(facts) or _write_rejection(facts[1:])
                or oci_read_rejection(segments[0]))

    # Flag names gate the command (`--with-decryption`, `--dry-run`) but must
    # never provide a read-only verb, so they are collected separately.
    flag_names = {
        t.split('=', 1)[0].lower() for seg in segments for t in seg
        if t.startswith('-') and t != '--'
    }

    for reason in (_credential_rejection(facts, flag_names),
                   next(filter(None, map(_redirect_rejection, segments, facts)), ''),
                   _write_rejection(facts),
                   next((f.group_rejection for f in facts if f.group_rejection), ''),
                   _pipeline_rejection(facts)):
        if reason:
            return reason

    if (facts[0].verb in READ_ONLY_VERBS or _is_real_dry_run(segments)
            or facts[0].listed_read):
        return ''

    # Unknown or absent operation.
    if facts[0].verb is None:
        return 'no recognised read verb was found in it'
    return "'%s' is not a recognised read-only operation" % facts[0].verb


def is_read_only_command(command: str) -> bool:
    """Whether *command* only reads, and is therefore allowed in Ask mode.

    Matches on the command's verb tokens, not a substring scan: a bare
    `verb in command` test classifies `az group delete --name my-logs-rg` as
    read-only because "logs" appears in the resource name.

    Classification looks only at the *operation* (the positional arguments), so
    neither an option name nor an option value can supply the verb
    (`aws ec2 terminate-instances --query Reservations` stays blocked). The
    command is split into shell segments and every deny rule applies across all
    of them, so a write behind `&&`, a pipe, a newline or a `$(...)` cannot ride
    in on a read-only first segment. Only the leading segment may carry the read
    verb; the rest must be text filters.

    Defaults to False: anything unrecognised is not read-only.
    """
    return not describe_rejection(command)


def is_diagnostic_ssh(command: str) -> bool:
    """Whether *command* is ssh running a read-only remote command."""
    segments, _reason = _split_segments_or_reason(command)
    if not segments:
        return False
    if analyze_segment(segments[0]).executable != 'ssh':
        return False
    return describe_rejection(command) == ''
