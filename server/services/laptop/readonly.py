"""What the server will send to a laptop: one read, with no shell.

A laptop command is always read-only, in every mode. The mode only decides
that for the server's own executors; a laptop runs under a person's own login,
often an admin one, so nothing that changes anything is ever sent to it.

These are the same rules the CLI applies again on the laptop
(cli/src/readonly.js), written twice on purpose: a command has to pass both,
and a monitor is saved against this copy alone. Both run the cases in
cli/test/vectors.json, so one cannot drift from the other unnoticed.

The rules read a command the way the program itself will, and where the two
could disagree the command is refused instead of guessed at:
  - the words that name the command come first and next to each other, so a
    flag in front of them cannot swallow one (`kubectl --image get run x` is
    `run`, not `get`);
  - a one-letter flag stands by itself with its value as the next word, so
    letters cannot hide in a cluster (`gh api -iXDELETE`);
  - every flag is checked wherever it appears, including where these rules
    would have read it as another flag's value.

aws and kubectl commands also pass the shared read-only classifier, as every
other executor's commands do.
"""

import re
import shlex
from typing import Dict, List, Optional

from utils.security.read_only_classifier import describe_rejection, split_segments

from services.laptop import apirules, cloudrules

# The programs the CLI has read-only rules for. A tool with no rules there is
# found and reported, and never run.
SUPPORTED_CLIS = ("aws", "kubectl", "gh", "gcloud", "az")

_SEPARATE = "write each one-letter flag by itself with its value as the next word"


def _flag_name(token: str) -> str:
    return token.split("=", 1)[0]


def _is_flag(token: str) -> bool:
    return token.startswith("-") and token != "-"


def _short(text: str, limit: int = 40) -> str:
    return str(text)[:limit]


def _flag_values(args: List[str], names) -> List[str]:
    """Every value given for one of *names*, in order: --flag value and --flag=value."""
    out = []
    for index, token in enumerate(args):
        for name in names:
            if token == name:
                out.append(args[index + 1] if index + 1 < len(args) else "")
            elif token.startswith(name + "="):
                out.append(token[len(name) + 1:])
    return out


def _positionals(tokens: List[str], flags_with_value) -> List[str]:
    """Tokens that are not flags or a flag's value."""
    out, skip = [], False
    for token in tokens:
        if skip:
            skip = False
            continue
        if _is_flag(token):
            skip = "=" not in token and token in flags_with_value
            continue
        out.append(token)
    return out


_CREDENTIAL_WORDS = {
    "key", "keys", "secret", "secrets", "credential", "credentials", "password", "passwords",
    "token", "tokens", "login", "sas",
}
_LOCAL_FILE = re.compile(r"(^|=)fileb?://")
_PARENT_SEGMENT = re.compile(r"(^|[/=])\.\.(/|\Z)")
_HOME_PATH = re.compile(r"(^|=)~")
_JOINED_SHORT_FLAG = re.compile(r"-[^-\d]")


def _leaves_folder(token: str) -> bool:
    """`..` as a whole path segment, or a path under the home folder."""
    return bool(_PARENT_SEGMENT.search(token) or _HOME_PATH.search(token))


def _joined_short_flag(args: List[str]) -> str:
    """-Aw, -ojson, -iXDELETE, -RAcme/api. A negative number (-1) is a value."""
    for token in args:
        if len(token) > 2 and _JOINED_SHORT_FLAG.match(token):
            return token
    return ""


# ---------------------------------------------------------------- aws

_AWS_GLOBAL_VALUE_FLAGS = {
    "--profile", "--region", "--output", "--query", "--color", "--cli-read-timeout",
    "--cli-connect-timeout", "--cli-binary-format", "--cli-error-format", "--endpoint-url",
    "--ca-bundle",
}
_AWS_GLOBAL_SWITCHES = {
    "--debug", "--no-verify-ssl", "--no-paginate", "--no-sign-request", "--no-cli-pager",
    "--cli-auto-prompt", "--no-cli-auto-prompt", "--version",
}
_AWS_GLOBAL_FLAGS = sorted(_AWS_GLOBAL_VALUE_FLAGS | _AWS_GLOBAL_SWITCHES)
# The aws CLI accepts a shortened flag (--endpoint for --endpoint-url,
# --with-decrypt for --with-decryption), so a prefix of one of these is refused too.
_AWS_REFUSED_FLAGS = {
    "--endpoint-url": "the endpoint is fixed by your own login",
    "--no-verify-ssl": "TLS checks stay on",
    "--ca-bundle": "TLS checks stay as configured",
    "--debug": "debug output includes request signing details",
    "--cli-auto-prompt": "it waits for input",
    "--with-decryption": "it returns a decrypted secret",
    "--cli-input-json": "it sets parameters these checks never see",
    "--cli-input-yaml": "it sets parameters these checks never see",
    "--follow": "it never finishes",
}
_AWS_READ_VERB = re.compile(
    r"(describe|list|get|batch-get|batch-describe|lookup|search|filter|head|check|simulate)(-|\Z)")
_AWS_NAME = re.compile(r"[a-z0-9-]+\Z")
# Reads of what a system stores, not of how it is doing.
_AWS_DATA_READS = {
    "dynamodb get-item", "dynamodb batch-get-item", "dynamodb query", "dynamodb scan",
    "s3api select-object-content", "kinesis get-records", "athena get-query-results",
    "sqs receive-message", "lightsail get-instance-access-details", "gamelift get-instance-access",
    "ec2 get-password-data", "backupstorage get-chunk", "glue get-connection",
    "glue get-connections", "amplify get-app", "amplify get-branch", "amplify list-apps",
    "amplify list-branches",
}
# Reads whose answer the aws CLI writes to a file named by a bare last word:
# every operation with a read verb and a blob body in the service definitions
# of aws-cli 2.36.2. Kept identical to AWS_FILE_READS in cli/src/readonly.js.
_AWS_FILE_READS = {
    "agenttoolkit get-skill-file", "apigateway get-export", "apigateway get-sdk",
    "appconfig get-configuration", "appconfig get-hosted-configuration-version",
    "appconfigdata get-latest-configuration", "appsync get-introspection-schema",
    "cloudfront get-connection-function", "cloudfront get-function",
    "codeartifact get-package-version-asset", "codeguruprofiler get-profile",
    "datazone get-lineage-event", "ebs get-snapshot-block", "geo-maps get-glyphs",
    "geo-maps get-sprites", "geo-maps get-static-map", "geo-maps get-style-descriptor",
    "geo-maps get-tile", "glacier get-job-output", "iot-data get-thing-shadow",
    "iotwireless get-position-estimate", "iotwireless get-resource-position",
    "kinesis-video-archived-media get-clip",
    "kinesis-video-archived-media get-media-for-fragment-list", "kinesis-video-media get-media",
    "lakeformation get-work-unit-results", "location get-map-glyphs", "location get-map-sprites",
    "location get-map-style-descriptor", "location get-map-tile",
    "medialive describe-input-device-thumbnail", "mediastore-data get-object",
    "medical-imaging get-image-frame", "medical-imaging get-image-set-metadata",
    "omics get-read-set", "omics get-reference", "s3api get-object",
    "s3api get-object-annotation", "s3api get-object-torrent",
    "sagemaker-geospatial get-tile", "schemas get-code-binding-source",
    "tnb get-sol-function-package-content", "tnb get-sol-function-package-descriptor",
    "tnb get-sol-network-package-content", "tnb get-sol-network-package-descriptor",
    "workmailmessageflow get-raw-message-content",
}
_PATH_START = re.compile(r"(/|~|\.)")


def _aws_flag_rejection(token: str) -> str:
    if not token.startswith("--"):
        return ""
    name = _flag_name(token)
    if len(name) < 3:
        return ""
    for full, reason in _AWS_REFUSED_FLAGS.items():
        if full == name:
            return "%s is refused: %s" % (name, reason)
        if full.startswith(name):
            return "%s is refused: the aws CLI reads it as %s" % (name, full)
    for full in _AWS_GLOBAL_FLAGS:
        if full != name and full.startswith(name):
            return "write %s in full: shortened flags are refused" % full
    return ""


def _aws_command(args: List[str]) -> Dict[str, object]:
    """The service and operation: after flags the aws CLI itself knows, and side by side."""
    index = 0
    while index < len(args) and _is_flag(args[index]):
        name = _flag_name(args[index])
        if name in _AWS_GLOBAL_VALUE_FLAGS:
            index += 1 if "=" in args[index] else 2
        elif name in _AWS_GLOBAL_SWITCHES:
            index += 1
        else:
            return {"problem": "put the service and operation first: %s cannot come before them"
                               % _short(name)}
    if index + 1 >= len(args):
        return {"problem": "an aws command needs a service and an operation"}
    if _is_flag(args[index + 1]):
        return {"problem": "name the operation right after the service"}
    return {"service": args[index], "operation": args[index + 1], "rest": args[index + 2:]}


def _aws_rejection(args: List[str]) -> str:
    for token in args:
        reason = _aws_flag_rejection(token)
        if reason:
            return reason
    if len(_flag_values(args, ["--profile"])) > 1:
        return "name --profile once"
    if any(_LOCAL_FILE.search(token) for token in args):
        return "reading a local file into the command is refused"
    command = _aws_command(args)
    if "problem" in command:
        return str(command["problem"])
    service, operation, rest = command["service"], command["operation"], command["rest"]
    if not _AWS_NAME.match(service) or not _AWS_NAME.match(operation):
        return "the service or operation name is not recognised"
    if any(_leaves_folder(token) for token in rest):
        return "a path that leaves the working folder is refused"
    if service == "s3":
        return "" if operation == "ls" else "'aws s3 %s' is not a read a laptop runs" % operation
    if service == "configure":
        return "" if operation in ("list", "list-profiles") \
            else "'aws configure %s' is not allowed" % operation
    if service == "logs" and operation == "tail":
        return ""
    if not _AWS_READ_VERB.match(operation):
        return "'%s' is not a read operation" % operation
    named = "%s %s" % (service, operation)
    if named in _AWS_DATA_READS or named in _AWS_FILE_READS:
        return "'aws %s' returns stored data or access details, which Aurora does not read" % named
    if any(word in _CREDENTIAL_WORDS for word in operation.split("-")):
        return "it returns a credential, key, secret or token"
    # Parameters are all --name value. A bare word that follows no flag is a
    # file to write, and so is a path that follows another bare word.
    for index, token in enumerate(rest):
        if _is_flag(token):
            continue
        if index == 0:
            return "a bare word after the operation is refused: parameters are --name value"
        if not _is_flag(rest[index - 1]) and _PATH_START.match(token):
            return "a trailing file path is refused"
    return ""


# ---------------------------------------------------------------- kubectl

# Flags of kubectl itself, known to it before it knows the command. Only these
# may come before the command.
_KUBECTL_LEADING_FLAGS = {"--context", "-n", "--namespace", "--request-timeout"}
_OWN_LOGIN = "credentials come from your own login"
_KUBECTL_REFUSED_FLAGS = {
    "--kubeconfig": "this laptop uses its own kubeconfig",
    "--kuberc": "this laptop uses its own settings",
    "--server": "the cluster is fixed by your own kubeconfig",
    "-s": "the cluster is fixed by your own kubeconfig",
    "--token": _OWN_LOGIN,
    "--as": "impersonation is not allowed",
    "--as-group": "impersonation is not allowed",
    "--as-uid": "impersonation is not allowed",
    "--user": _OWN_LOGIN,
    "--cluster": "the cluster is chosen with --context",
    "--client-certificate": _OWN_LOGIN,
    "--client-key": _OWN_LOGIN,
    "--certificate-authority": "TLS checks stay as configured",
    "--tls-server-name": "TLS checks stay as configured",
    "--insecure-skip-tls-verify": "TLS checks stay on",
    "--insecure-skip-tls-verify-backend": "TLS checks stay on",
    "--username": _OWN_LOGIN,
    "--password": _OWN_LOGIN,
    "--cache-dir": "it writes files outside the scratch folder",
    "--log-file": "it writes a file",
    "--log-dir": "it writes files",
    "--profile": "it writes a file",
    "--profile-output": "it writes a file",
    "--output-directory": "it writes files",
    "-f": "reading local files, or following output, is refused",
    "--filename": "reading local files is refused",
    "-k": "reading local files is refused",
    "--kustomize": "reading local files is refused",
    "--template": "it reads a template from a file; write it inline with -o go-template=...",
    "--flatten": "it prints the credentials stored in the kubeconfig",
    "--follow": "it never finishes",
    "-w": "it never finishes",
    "--watch": "it never finishes",
    "--watch-only": "it never finishes",
}
_KUBECTL_MAY_BE_TURNED_OFF = {"--watch", "--watch-only", "--follow"}
_TURNED_OFF = re.compile(r"=(false|0)\Z", re.IGNORECASE)
_KUBECTL_READS = {
    "get", "describe", "logs", "top", "version", "api-resources", "api-versions", "explain", "events",
}
# `config view` is left out: even with its redaction it prints what the
# kubeconfig stores for each login, which can include a token or client secret.
_KUBECTL_CONFIG_READS = {"get-contexts", "current-context", "get-clusters", "get-users"}
_KUBECTL_RAW_PREFIXES = (
    "/healthz", "/readyz", "/livez", "/version", "/metrics", "/apis/metrics.k8s.io",
    "/apis/custom.metrics.k8s.io", "/apis/external.metrics.k8s.io",
)
# What -o may name. Every form that reads its template from a file prints that
# file, so only these are allowed.
_KUBECTL_OUTPUTS = {"json", "yaml", "wide", "name", "plaintext", "plaintext-openapiv2"}
_KUBECTL_INLINE_OUTPUTS = ("jsonpath=", "jsonpath-as-json=", "custom-columns=", "go-template=")
_SECRETS = re.compile(r"secrets?\Z", re.IGNORECASE)


def _names_secrets(word: str) -> bool:
    """`secret`, `secrets`, `secret/name`, `pods,secrets`, `secrets.v1`."""
    return any(_SECRETS.match(part.split("/")[0].split(".")[0]) for part in word.split(","))


def _kubectl_command(args: List[str]) -> Dict[str, object]:
    index = 0
    while index < len(args) and _is_flag(args[index]):
        name = _flag_name(args[index])
        if name not in _KUBECTL_LEADING_FLAGS:
            return {"problem": "put the command first: only --context and -n may come before it, "
                               "not %s" % _short(name)}
        index += 1 if "=" in args[index] else 2
    if index >= len(args):
        return {"problem": "no kubectl command was given"}
    return {"verb": args[index], "rest": args[index + 1:]}


def _kubectl_output_rejection(args: List[str]) -> str:
    for value in _flag_values(args, ["-o", "--output"]):
        inline = any(value.startswith(p) and len(value) > len(p) for p in _KUBECTL_INLINE_OUTPUTS)
        if value not in _KUBECTL_OUTPUTS and not inline:
            return ("-o %s is refused: use json, yaml, wide, name, or an inline jsonpath=, "
                    "custom-columns= or go-template=" % _short(value))
    return ""


def _kubectl_raw_rejection(args: List[str], verb: str) -> Optional[str]:
    paths = _flag_values(args, ["--raw"])
    if not paths:
        return None
    if verb != "get":
        return "--raw is only allowed with get"
    if len(paths) > 1:
        return "name --raw once"
    path = paths[0].split("?")[0]
    if _leaves_folder(path) or "%" in path or "\\" in path or "//" in path:
        return "--raw takes a plain path: no .., no encoded characters"
    if any(path == p or path.startswith(p + "/") for p in _KUBECTL_RAW_PREFIXES):
        return ""
    return "--raw is limited to health, version and metrics paths"


def _kubectl_rejection(args: List[str]) -> str:
    joined = _joined_short_flag(args)
    if joined:
        return "%s is refused: %s (-n kube-system, -o json)" % (_short(joined, 12), _SEPARATE)
    if "--" in args:
        return "a command after -- is refused"
    for token in args:
        name = _flag_name(token)
        reason = _KUBECTL_REFUSED_FLAGS.get(name)
        if reason and not (name in _KUBECTL_MAY_BE_TURNED_OFF and _TURNED_OFF.search(token)):
            return "%s is refused: %s" % (name, reason)
    if len(_flag_values(args, ["--context"])) > 1:
        return "name --context once"
    command = _kubectl_command(args)
    if "problem" in command:
        return str(command["problem"])
    verb, rest = command["verb"], command["rest"]
    output = _kubectl_output_rejection(args)
    if output:
        return output
    raw = _kubectl_raw_rejection(args, verb)
    if raw is not None:
        return raw
    sub = rest[0] if rest and not _is_flag(rest[0]) else ""
    if verb == "config":
        if sub in _KUBECTL_CONFIG_READS:
            return ""
        return ("'kubectl config %s' is not a read a laptop runs" % _short(sub, 24)).replace(" '", "'")
    if verb == "auth":
        return "" if sub in ("can-i", "whoami") else "'kubectl auth %s' is not a read" % _short(sub, 24)
    if verb == "cluster-info":
        # `cluster-info dump` is found by kubectl wherever the word stands.
        words = _positionals(rest, _KUBECTL_LEADING_FLAGS)
        return "'kubectl cluster-info %s' is not allowed" % _short(words[0], 24) if words else ""
    if verb == "rollout":
        # `rollout status` waits for the rollout to finish, which a stuck one never does.
        return "" if sub == "history" \
            else "'kubectl rollout %s' is not a read that answers at once" % _short(sub, 24)
    if verb not in _KUBECTL_READS:
        return "'kubectl %s' is not a read a laptop runs" % _short(verb, 24)
    if verb in ("get", "describe"):
        # Every bare word is checked, not only the ones that look like a
        # resource: which words are a flag's value is kubectl's call, not ours.
        # A namespace is skipped, unless -n is itself the value of the flag in
        # front of it (-L -n secrets).
        for index, token in enumerate(rest):
            after_namespace = index > 0 and rest[index - 1] in ("-n", "--namespace") and not (
                index > 1 and _is_flag(rest[index - 2]) and "=" not in rest[index - 2])
            if not _is_flag(token) and not after_namespace and _names_secrets(token):
                return "it returns a credential, key, secret or token"
    return ""


def _is_rollout_history(args: List[str]) -> bool:
    command = _kubectl_command(args)
    rest = command.get("rest") or []
    return command.get("verb") == "rollout" and bool(rest) and rest[0] == "history"


# ---------------------------------------------------------------- gh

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
# `gh api` reads by default and writes as soon as it is given a method or a field.
_GH_API_WRITE_FLAGS = {"-X", "--method", "-f", "--raw-field", "-F", "--field", "--input"}
# Every flag `gh api` may be given, and whether it takes a value. Anything else
# is refused, so a flag gh adds later cannot turn a GET into a write.
_GH_API_FLAGS = {
    "-i": False, "--include": False, "--paginate": False, "--slurp": False, "--silent": False,
    "-q": True, "--jq": True, "-t": True, "--template": True, "--cache": True,
    "--hostname": True, "-H": True, "--header": True, "-p": True, "--preview": True,
}
_GH_API_HEADERS = re.compile(r"(accept|x-github-api-version)\s*:", re.IGNORECASE)
_GH_STATUS_VALUE_FLAGS = {"-o", "--org", "-e", "--exclude"}
# gh's jq reads the whole environment of the process through `env` and `$ENV`.
_READS_ENVIRONMENT = re.compile(r"(^|[^.\w$])env\b|\$ENV\b|\$__", re.ASCII)
_URL_FORM = re.compile(r"[\w.-]+@[\w.-]+:", re.ASCII)
# OWNER/REPO or HOST/OWNER/REPO. gh also takes a URL here and reads the host from it.
_GH_REPO = re.compile(r"(?:[a-z0-9.-]+/)?[a-z0-9][a-z0-9-]*/[a-z0-9._-]+\Z", re.IGNORECASE)


def _gh_api_rejection(args: List[str]) -> str:
    for token in args:
        name = _flag_name(token)
        if name in _GH_API_WRITE_FLAGS:
            return "'gh api' with %s can change data; only a plain GET is allowed" % _short(name, 12)
    if len(args) < 2 or _is_flag(args[1]):
        return "'gh api' needs an endpoint right after it"
    endpoint = args[1]
    if "://" in endpoint:
        return "'gh api' takes a path, not a full URL"
    path = endpoint.split("?")[0]
    if _leaves_folder(path) or "%" in path or "\\" in path:
        return "'gh api' takes a plain path: no .., no encoded characters"
    if path.lstrip("/").lower().startswith("graphql"):
        return "'gh api graphql' can run mutations"
    index = 2
    while index < len(args):
        token = args[index]
        if not _is_flag(token):
            return "'gh api' takes one endpoint and nothing else"
        name = _flag_name(token)
        if name not in _GH_API_FLAGS:
            return "'gh api' does not take %s here; only a plain GET is allowed" % _short(name, 24)
        if _GH_API_FLAGS[name]:
            attached = "=" in token
            if not attached and index + 1 >= len(args):
                return "%s needs a value" % name
            value = token[len(name) + 1:] if attached else args[index + 1]
            if name in ("-H", "--header") and not _GH_API_HEADERS.match(value):
                return "only an Accept or X-GitHub-Api-Version header may be set"
            if not attached:
                index += 1
        index += 1
    return ""


def _gh_rejection(args: List[str]) -> str:
    joined = _joined_short_flag(args)
    if joined:
        return "%s is refused: %s (-R OWNER/REPO, -L 5)" % (_short(joined, 12), _SEPARATE)
    if "--" in args:
        return "a command after -- is refused"
    if not args:
        return "no gh command was given"
    group = args[0]
    action = args[1] if len(args) > 1 else None
    if _is_flag(group):
        return "put the command first: gh pr list --repo OWNER/REPO"
    # `-w` is --web everywhere except `gh run list`, where it names a workflow.
    workflow_flag = group == "run" and action == "list"
    for token in args:
        name = _flag_name(token)
        if name == "--web" or (name == "-w" and not workflow_flag):
            return "it opens a browser"
        if name == "--show-token":
            return "it prints a token"
    for expression in _flag_values(args, ["--jq", "-q"]):
        if _READS_ENVIRONMENT.search(expression):
            return "a --jq expression may not read the environment"
    # A login is named once: gh uses the last of a repeated flag.
    for names in (("--repo", "-R"), ("--owner",), ("--hostname",)):
        if len(_flag_values(args, names)) > 1:
            return "name %s once" % names[0]
    for repo in _flag_values(args, ["--repo", "-R"]):
        if not _GH_REPO.match(repo):
            return "write the repository as OWNER/REPO"
    if group == "api":
        return _gh_api_rejection(args)
    if group == "status":
        return "'gh status' takes no subcommand" \
            if _positionals(args[1:], _GH_STATUS_VALUE_FLAGS) else ""
    allowed = _GH_READS.get(group)
    if allowed is None:
        return "'gh %s' is not a read a laptop runs" % _short(group, 24)
    if action is None or _is_flag(action):
        return "'gh %s' needs its subcommand right after it" % group
    if action not in allowed:
        return "'gh %s %s' is not a read" % (group, _short(action, 24))
    if group == "auth" and "-t" in args:
        return "it prints a token"
    # gh takes a pull request, issue or repository as a URL, and then reads the
    # host and owner from the URL, whatever --repo says.
    if any(not _is_flag(t) and ("://" in t or _URL_FORM.match(t)) for t in args):
        return "name the repository with --repo OWNER/REPO, not a URL"
    return ""


# ---------------------------------------------------------------- entry

_RULES = {
    "aws": _aws_rejection, "kubectl": _kubectl_rejection, "gh": _gh_rejection,
    "gcloud": cloudrules.gcloud_rejection, "az": cloudrules.az_rejection,
    # Not a program: the laptop makes one listed request to a tool's own API.
    apirules.PROGRAM: apirules.rejection,
}
# Read by their own lists alone. The shared classifier reads a command group as
# a verb when it is spelled like one (gh's `run` and `api`, gcloud's `run` for
# Cloud Run), and knows nothing of a request to a tool's API. Each of these has
# a list of what it may be, which is the stricter test.
_OWN_RULES_ONLY = ("gh", "gcloud", "az", apirules.PROGRAM)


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
    if argv[0] not in _RULES:
        return ("'%s' is not a program a laptop runs for Aurora (it runs: %s, and `api` for a "
                "tool read through its own API)" % (argv[0][:24], ", ".join(SUPPORTED_CLIS)))
    if len(argv) > 200 or any(len(token) > 8192 or "\0" in token for token in argv):
        return "the command is too long"
    args = argv[1:]
    reason = _RULES[argv[0]](args)
    if reason or argv[0] in _OWN_RULES_ONLY:
        return reason
    if argv[0] == "kubectl" and _is_rollout_history(args):
        # The shared classifier reads `rollout` as a write. Its history is a
        # read, and what changed last is the first thing an investigation asks.
        return ""
    return describe_rejection(command)


def to_argv(command: str) -> list:
    """*command* as the argument list the laptop will start, with no shell."""
    return shlex.split(command.strip())
