"""What the server will send to a laptop: one read, with no shell.

A laptop command is always read-only, in every mode. The mode only decides
that for the server's own executors; a laptop runs under a person's own login,
often an admin one, so nothing that changes anything is ever sent to it.

The CLI holds its own copy of these rules (cli/src/readonly.js) and applies
them again. A command has to pass both.
"""

import shlex

from utils.security.read_only_classifier import describe_rejection, split_segments

# Flags that point a CLI somewhere other than where the engineer signed in, or
# that swap in a different identity. Keyed by the program they belong to.
_REDIRECTING_FLAGS = {
    "kubectl": {
        "--kubeconfig", "--server", "-s", "--token", "--as", "--as-group", "--as-uid",
        "--user", "--cluster", "--client-certificate", "--client-key",
        "--certificate-authority", "--insecure-skip-tls-verify", "--username", "--password",
    },
    "aws": {"--endpoint-url", "--no-verify-ssl", "--ca-bundle"},
    "gcloud": {"--impersonate-service-account", "--access-token-file", "--account",
               "--configuration"},
    "az": set(),
    "gh": set(),
}
# Flags that turn a read into one that returns a credential.
_REVEALING_FLAGS = {"--show-token", "--with-decryption", "--show-secrets", "--decrypt"}

# gh is a small, fixed command set, and the shared classifier reads two of its
# groups as verbs (`run`, `api`). Its reads are listed here instead.
_GH_READS = {
    "pr": {"list", "view", "status", "diff", "checks"},
    "issue": {"list", "view", "status"},
    "run": {"list", "view"},
    "workflow": {"list", "view"},
    "release": {"list", "view"},
    "repo": {"list", "view"},
    "search": {"code", "commits", "issues", "prs", "repos"},
    "label": {"list"},
    "ruleset": {"list", "view", "check"},
    "cache": {"list"},
    "auth": {"status"},
}
_GH_BARE_READS = {"status"}
# `gh api` reads by default and writes as soon as it is given a method or a field.
_GH_API_WRITE_FLAGS = {"-X", "--method", "-f", "--raw-field", "-F", "--field", "--input"}
_GH_FLAGS_WITH_VALUE = {
    "-R", "--repo", "-L", "--limit", "--json", "-q", "--jq", "-t", "--template",
    "-s", "--state", "-B", "--base", "-H", "--head", "-b", "--branch", "--workflow",
    "-e", "--event", "-u", "--user", "-a", "--assignee", "-A", "--author", "-l", "--label",
    "-S", "--search", "--hostname", "--header", "--cache", "-j", "--job",
    "--status", "--commit", "--created", "--owner", "--language", "--sort", "--order",
    "--match", "--visibility", "--topic", "--milestone", "--app", "--mention", "--attempt",
}

# The programs the CLI has read-only rules for (cli/src/readonly.js). A tool with
# no rules there is found and reported, and never run.
SUPPORTED_CLIS = ("aws", "kubectl", "gh")


def _flag_name(token: str) -> str:
    return token.split("=", 1)[0]


def _positionals(tokens: list, flags_with_value: set) -> list:
    """Tokens that are not flags or a flag's value."""
    out, skip = [], False
    for token in tokens:
        if skip:
            skip = False
            continue
        if token.startswith("-") and token != "-":
            skip = "=" not in token and token in flags_with_value
            continue
        out.append(token)
    return out


def _gh_rejection(argv: list) -> str:
    args = argv[1:]
    # `-w` is --web everywhere except `gh run list`, where it names a workflow.
    with_value = set(_GH_FLAGS_WITH_VALUE)
    probe = _positionals(args, with_value | {"-w"})
    if probe[:2] == ["run", "list"]:
        with_value.add("-w")
    words = _positionals(args, with_value)
    if not words:
        return "no gh command was given"
    for token in args:
        name = _flag_name(token)
        if name == "--web" or (name == "-w" and "-w" not in with_value):
            return "it opens a browser"
    group = words[0]
    if group == "api":
        for token in args:
            name = _flag_name(token)
            if name in _GH_API_WRITE_FLAGS or (token.startswith("-X") and len(token) > 2):
                return "'gh api' with %s can change data; only a plain GET is allowed" % name[:8]
        if len(words) < 2:
            return "'gh api' needs an endpoint"
        if words[1].lstrip("/").lower().startswith("graphql"):
            return "'gh api graphql' can run mutations"
        return ""
    if group in _GH_BARE_READS and len(words) == 1:
        return ""
    allowed = _GH_READS.get(group)
    if allowed is None:
        return "'gh %s' is not a read a laptop runs" % group[:24]
    if len(words) < 2:
        return "'gh %s' needs a subcommand" % group
    if words[1] not in allowed:
        return "'gh %s %s' is not a read" % (group, words[1][:24])
    return ""


def _flag_rejection(argv: list) -> str:
    program = argv[0]
    redirecting = _REDIRECTING_FLAGS.get(program, set())
    for token in argv[1:]:
        name = _flag_name(token)
        if name in redirecting:
            return "%s is refused: a laptop command uses the login and target the engineer already has" % name
        if name in _REVEALING_FLAGS:
            return "%s is refused: it returns a credential" % name
        if token.startswith(("file://", "fileb://")) or "=file://" in token or "=fileb://" in token:
            return "reading a local file into the command is refused"
    if program == "kubectl" and "--raw" in argv and "config" in argv:
        return "--raw is refused: it prints the credentials stored in the kubeconfig"
    return ""


_KUBECTL_FLAGS_WITH_VALUE = {"--context", "-n", "--namespace", "-o", "--output", "--revision"}


def _is_rollout_history(argv: list) -> bool:
    words = _positionals(argv[1:], _KUBECTL_FLAGS_WITH_VALUE)
    return len(words) >= 3 and words[0] == "rollout" and words[1] == "history"


def rejection(command: str) -> str:
    """Why *command* cannot be sent to a laptop, or '' when it can."""
    command = (command or "").strip()
    if not command:
        return "no command was given"
    segments = split_segments(command)
    if segments is None or len(segments) != 1:
        return ("a laptop command runs with no shell: no pipes, chaining or redirection. "
                "Shape the output with the CLI's own flags (--query, -o jsonpath, --json, --jq)")
    try:
        argv = shlex.split(command)
    except ValueError:
        return "the command could not be parsed"
    if not argv:
        return "no command was given"
    if argv[0] not in SUPPORTED_CLIS:
        return "'%s' is not a program a laptop runs for Aurora (it runs: %s)" % (
            argv[0][:24], ", ".join(SUPPORTED_CLIS))
    reason = _flag_rejection(argv)
    if reason:
        return reason
    if argv[0] == "gh":
        return _gh_rejection(argv)
    if argv[0] == "kubectl" and _is_rollout_history(argv):
        # The shared classifier reads `rollout` as a write. Its history is a
        # read, and what changed last is the first thing an investigation asks.
        return ""
    return describe_rejection(command)


def to_argv(command: str) -> list:
    """*command* as the argument list the laptop will start, with no shell."""
    return shlex.split(command.strip())
