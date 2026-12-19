"""Grammar of the Oracle Cloud CLI (`oci`): is one invocation a read, and may
the OCI connector run it?

The generic classifier takes the first positional that looks like a verb. That
does not hold for `oci`: its commands are `oci <service> <resource...> <action>
[options]`, dozens of service and resource names lead with a read verb
(`log-group`, `view`, `query`, `config`), and an unknown option was assumed to
take a value, so `oci logging log-group --no-retry delete` lost its `delete`.

`oci` has a property the generic classifier cannot assume: no command takes a
positional operand. So once the root options are removed (a closed set with
known arity), the leading run of words is the whole command path and its last
word is the action. That word is held to a short vocabulary of read actions,
and everything else is refused.

Both functions take the words of one invocation, already split: the connector
runs exactly those words as an argument list, so nothing here has to reason
about shell syntax.
"""

from __future__ import annotations

import re
from typing import NamedTuple

# The CLI puts a region straight into the API hostname, so it is held to the
# shape of a real region identifier, matched whole (`$` would let a newline by).
OCI_REGION = re.compile(r"[a-z]{2,3}(?:-[a-z]+){1,3}-\d{1,2}", re.ASCII)

# Root options of `oci` (cli_root.py, oci-cli 3.99.0; a test compares these with
# the installed CLI). They are accepted anywhere on the line, including between
# the words of the command path. The arity matters: a boolean treated as
# value-taking would swallow the action that follows it.
ROOT_VALUE_OPTIONS = frozenset({
    '--config-file', '--profile', '--cli-rc-file', '--defaults-file',
    '--opc-request-id', '--opc-client-request-id', '--request-id', '--region',
    '--endpoint', '--connection-timeout', '--read-timeout',
    '--federation-endpoint', '--cert-bundle', '--output', '--query', '--auth',
    '--auth-purpose', '--generate-param-json-input', '--proxy',
    '--max-retries', '--enable-propagation',
})
ROOT_BOOLEAN_OPTIONS = frozenset({
    '-v', '--version', '--release-info', '--latest-version',
    '--realm-specific-endpoint', '--enable-dual-stack', '--raw-output',
    '--generate-full-command-json-input', '--no-retry', '-d', '--debug',
    '-i', '--cli-auto-prompt', '-?', '-h', '--help',
})
# With no command path, only these make a complete (and harmless) invocation.
_INFO_OPTIONS = frozenset({'-v', '--version', '-?', '-h', '--help'})
HELP_OPTIONS = ('-h', '--help', '-?')

# A read is an action that leads with one of these words...
READ_ACTION_LEADS = frozenset({'list', 'get', 'summarize', 'search', 'head'})
# ...or is exactly one of these, which read but do not lead with a read word.
READ_ACTIONS = frozenset({'structured-search', 'free-text-search', 'request-summarized-usages'})
# Named like reads, but each starts work instead of reporting state: by the
# first word of the path, or the first two. Found by comparing every read-named
# command of the CLI with the HTTP method it sends.
_NOT_READS = {
    ('generative-ai-inference',): 'it runs an AI model',
    ('rover',): 'it talks to a Roving Edge device, not to the tenancy',
    ('vn-monitoring', 'path-analysis'): 'it starts a network path analysis',
}

# The services the Oracle Cloud connector reads: the first word of the command
# path. A read-named command is not enough for the connector, because many
# reads return a secret beside the state they report, under a field name that
# says nothing (a connection's `ssh-key`, a monitor's request body, a user's
# TOTP `seed`). Every field these services can return has been looked at, and
# connectors/oci_connector/redact.py removes the ones that hold a secret; a
# test walks the installed CLI and fails on a field nobody has looked at
# (tests/connectors/oci/test_oci_cli_contract.py). Add a service there first.
CONNECTOR_SERVICES = frozenset({
    'announce', 'api-gateway', 'audit', 'autoscaling', 'bastion', 'bv', 'ce', 'certificates', 'compute',
    'compute-management', 'container-instances', 'database-management', 'db', 'disaster-recovery', 'dns',
    'events', 'fn', 'fs', 'goldengate', 'health-checks', 'iam', 'integration', 'kms', 'lb', 'limits',
    'logging', 'logging-search', 'monitoring', 'mysql', 'network', 'nlb', 'nosql', 'ons', 'opsi', 'os',
    'psql', 'queue', 'redis', 'resource-manager', 'sch', 'search', 'streaming', 'usage-api',
    'vn-monitoring', 'waf', 'work-requests',
})

# Words that mark a command path as returning credential material: the
# classifier's CREDENTIAL_WORDS (a test checks that) plus spellings OCI uses
# (`get-windows-initial-creds`, `ip-sec-psk`, `generate-wallet`).
OCI_CREDENTIAL_WORDS = frozenset({
    'key', 'keys', 'credential', 'credentials', 'secret', 'secrets',
    'password', 'passwords', 'token', 'tokens', 'sas', 'kerberos',
    'creds', 'cred', 'psk', 'psks', 'wallet', 'wallets', 'passphrase', 'passphrases',
})
_CREDENTIAL_REASON = 'it returns a credential, key, secret or token'

# Options that name a local file or directory, to write or to read; `-`
# (standard output) is the only value allowed. The suffixes cover the names a
# walk of every read command finds and the ones a later version may add.
FILE_OPTIONS = frozenset({'--file', '--db-token-location'})
_FILE_OPTION_SUFFIXES = ('-file', '-file-path', '-dir', '-directory')

# A read that takes `--file` streams a body instead of printing JSON. About
# fifty commands do, and most return stored content wholesale: objects, model
# artifacts, repository source, reports. These return diagnostics, and so are
# the only ones allowed (with `--file -`).
STREAMED_READS = frozenset({
    ('compute', 'console-history', 'get-content'),
    ('db', 'console-history', 'get-console-history-content'),
    ('data-flow', 'run', 'get-log'),
    ('dns', 'zone', 'get-zone-content'),
    ('generative-ai-agent', 'data-ingestion-job', 'get-log-content'),
})
# Reads that print what the tenancy stores, not how it is running, by the last
# two words of the path.
_STORED_DATA_READS = {
    ('object', 'get'): 'it downloads the contents of a stored object',
    ('row', 'get'): 'it returns a stored table row',
    ('message', 'get'): 'it reads the messages of a stream',
    ('messages', 'get-messages'): 'it consumes messages from a queue',
}

# Refused by the connector whatever the command: each makes it run as someone
# else, against somewhere else, or interactively. `--auth instance_principal`
# would act as the host Aurora runs on, not as the connected tenancy's user.
_IDENTITY_REASON = "it passes '%s', which would change the identity or endpoint the command runs against"
REFUSED_OPTIONS = {
    **dict.fromkeys(('--auth', '--auth-purpose', '--profile', '--config-file', '--cli-rc-file',
                     '--defaults-file', '--endpoint', '--federation-endpoint', '--cert-bundle',
                     '--proxy'), _IDENTITY_REASON),
    **dict.fromkeys(('-i', '--cli-auto-prompt'), "it passes '%s', which starts an interactive prompt"),
    **dict.fromkeys(('-d', '--debug'), "it passes '%s', whose debug output includes signed request headers"),
    **dict.fromkeys(('--latest-version', '--release-info'),
                    "it passes '%s', which contacts a site other than Oracle Cloud"),
}
# How the result is shaped. The connector takes these off the command and
# applies them itself, after it has removed secret fields from the result.
OUTPUT_VALUE_OPTIONS = frozenset({'--query', '--output'})
OUTPUT_FLAG = '--raw-output'
# The root command's one-letter options. Click reads `-dc` at the root as `-d`
# plus a `-c` it passes on, so a bundle holding one of these sets a root option.
_ROOT_SHORT_LETTERS = frozenset('divh?')


class OciCommand(NamedTuple):
    path: tuple    # service, resource..., action
    tail: tuple    # the command's own options and their values
    root: tuple    # (name, value or None) of each root option given


def _is_option(token: str) -> bool:
    return token.startswith('-') and token != '-'


def parse_oci(tokens: list) -> OciCommand:
    """Split the words after `oci` into root options, command path and the command's own options."""
    root, rest = [], []
    i = 1
    while i < len(tokens):
        name, _, value = tokens[i].partition('=')
        i += 1
        if name in ROOT_VALUE_OPTIONS:
            if '=' not in tokens[i - 1] and i < len(tokens):
                value = tokens[i]
                i += 1
            root.append((name, value))
        elif name in ROOT_BOOLEAN_OPTIONS:
            root.append((name, None))
        else:
            rest.append(tokens[i - 1])
    split = next((k for k, token in enumerate(rest) if _is_option(token)), len(rest))
    return OciCommand(tuple(rest[:split]), tuple(rest[split:]), tuple(root))


def split_output_options(argv: list) -> tuple:
    """``(argv without the output options, {option: value})``. Raises ValueError for one with no value.

    They are removed wherever they stand, so a command cannot keep one by
    placing it after its own options. The caller judges what is left: this
    reading and `parse_oci`'s can differ (`--request-id --query x`), and only
    what is left runs.
    """
    kept, shaping, words = argv[:1], {}, iter(argv[1:])
    for word in words:
        name, equals, value = word.partition('=')
        if name in OUTPUT_VALUE_OPTIONS:
            value = value if equals else next(words, None)
            if not value or (not equals and _is_option(value)):
                raise ValueError("'%s' needs a value" % name)
            shaping[name] = value
        elif name == OUTPUT_FLAG:
            shaping[name] = True
        else:
            kept.append(word)
    return kept, shaping


def _file_option_values(tail: tuple) -> list:
    """`(name, value)` for each option in *tail* that names a local file.

    A missing value is reported as ''. The option's own arity is not known, so
    a name is matched wherever it appears: over-matching refuses, never allows.
    """
    found = []
    for i, token in enumerate(tail):
        name, equals, value = token.partition('=')
        if _is_option(name) and (name in FILE_OPTIONS or name.endswith(_FILE_OPTION_SUFFIXES)):
            found.append((name, value if equals else ''.join(tail[i + 1:i + 2])))
    return found


def _credential_rejection(path: tuple) -> str:
    """Why this command path hands back credential material, or ''."""
    action_words = set(path[-1].split('-'))
    if OCI_CREDENTIAL_WORDS & {word for token in path for word in token.split('-')}:
        return _CREDENTIAL_REASON
    # The bundle type can ask for the certificate's private key.
    if path[-2:] == ('certificate-bundle', 'get'):
        return _CREDENTIAL_REASON
    # Terraform state, plans, configuration and trace logs routinely embed secrets.
    if 'tf' in action_words or path[-1] == 'get-detailed-log-content':
        return _CREDENTIAL_REASON
    # A VPN device configuration carries the tunnel's shared secret.
    vpn = any(t.startswith(('ip-sec', 'ipsec')) or 'cpe' in t.split('-') for t in path[:-1])
    if vpn and action_words & {'config', 'content'}:
        return _CREDENTIAL_REASON
    return ''


def _stored_data_rejection(path: tuple, files: list) -> str:
    """Why a read by name still hands back or takes away stored data, or ''."""
    if path[-2:] in _STORED_DATA_READS:
        return _STORED_DATA_READS[path[-2:]]
    if path[0] == 'devops' and {'diff', 'diffs', 'lines'} & set(path[-1].split('-')):
        return 'it returns the source code of a repository'
    for name, value in files:
        if value != '-':
            return "it names a local file with '%s' (only '-', standard output, is allowed)" % name
    if files and path not in STREAMED_READS:
        return ('it downloads stored content; only console history, run logs '
                'and DNS zone contents may be read this way')
    return ''


def _option_rejection(argv: list, command: OciCommand) -> str:
    """Why an option on *argv* changes who or where it runs as, or ''."""
    for token in filter(_is_option, argv[1:]):
        name = token.partition('=')[0]
        if name in REFUSED_OPTIONS:
            return REFUSED_OPTIONS[name] % name
        known = name in ROOT_BOOLEAN_OPTIONS or name in ROOT_VALUE_OPTIONS
        if (not known and not token.startswith('--') and len(token) > 2
                and _ROOT_SHORT_LETTERS.intersection(token[1:])):
            return ("'%s' would be read as bundled one-letter options, one of them a root "
                    'option; write options separately' % token[:40])
    for name, value in command.root:
        if name == '--region' and not OCI_REGION.fullmatch(value or ''):
            return 'the --region value is not an Oracle Cloud region identifier such as us-ashburn-1'
    return ''


def oci_read_rejection(tokens: list) -> str:
    """Why the `oci` invocation *tokens* is not a read, or '' when it is.

    The options that switch identity or endpoint are refused here too: Ask
    mode's terminal could otherwise act as the host (`--auth instance_principal`).
    """
    if tokens[0] != 'oci':  # a leading `VAR=value`, or a path to some other `oci`
        return "it starts with '%s', not with oci" % tokens[0][:40]
    command = parse_oci(tokens)
    path, tail = command.path, command.tail
    reason = _option_rejection(tokens, command)
    if reason:
        return reason
    if not path:
        info = not tail and any(name in _INFO_OPTIONS for name, _ in command.root)
        return '' if info else 'no oci operation was found in it'
    # `oci <command path> --help`, nothing else: the CLI prints help and runs nothing.
    if tokens[1:-1] == list(path) and tokens[-1] in HELP_OPTIONS:
        return ''
    # The CLI replaces any parameter value written `file://path` with that
    # file's contents, which would then travel to Oracle or into an error.
    if any('file://' in token.lower() for token in tokens):
        return "it reads a parameter value from a local file ('file://')"
    if any(token.partition('=')[0] == '--from-json' for token in tail):
        return "'--from-json' reads the command's parameters from a file, so what would run cannot be checked"
    action = path[-1]
    if action not in READ_ACTIONS and action.split('-', 1)[0] not in READ_ACTION_LEADS:
        return "'%s' is not a read-only oci operation" % action
    not_a_read = _NOT_READS.get(path[:1]) or _NOT_READS.get(path[:2])
    if not_a_read:
        return not_a_read
    return _credential_rejection(path) or _stored_data_rejection(path, _file_option_values(tail))


def oci_connector_rejection(argv: list) -> str:
    """Why the Oracle Cloud connector will not run *argv*, or ''.

    The connector holds the tenancy's signing key and is read-only in every
    mode, so on top of the read rule nothing may switch the identity or the
    endpoint the key is used against, and it reads only the services whose
    results it knows how to clear of secrets.
    """
    command = parse_oci(argv)
    reason = oci_read_rejection(argv)
    if not reason and command.path and command.path[0] not in CONNECTOR_SERVICES:
        reason = ("the connector does not read the '%s' service: its results have not been "
                  'checked for secrets' % command.path[0][:40])
    return reason
