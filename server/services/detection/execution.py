"""Execute one check and judge its output. No Celery, no database.

Kept apart from the scheduler in runner.py so the rules that decide what a
check may run, and when a run counts as healthy, can be tested on their own.
"""

import contextlib
import json
import os
import re
import shlex
import threading
import logging

from utils.terminal.isolation import pod_isolation_enabled
from contextlib import contextmanager

from services.detection import PROVIDER_LAPTOP, PROVIDER_ONPREM_KUBECTL, STATUS_ERROR
from services.detection import window
from services.detection.assertion import Verdict, evaluate
from utils.log_sanitizer import sanitize
from utils.security.read_only_classifier import describe_rejection

logger = logging.getLogger(__name__)

# Short on purpose: checks share workers with investigations, and a check that
# needs longer than this is the wrong shape for something run every few minutes.
COMMAND_TIMEOUT_SECONDS = 30
# Checks only ever run in the read-only mode cloud_exec already enforces.
_READ_ONLY_MODE = "ask"
# A tool call, or the build of the tool set, past its limit cannot be stopped: its
# thread runs until the request ends. A source that answers slowly on purpose
# would otherwise pile those up, so at most this many run at once in a worker;
# past it a check is not called.
_MAX_TOOL_CALLS = 4
# How long the build of a user's tool set may take before a tool check gives up on it.
_TOOLS_SECONDS = 120
_tool_calls = threading.BoundedSemaphore(_MAX_TOOL_CALLS)


def _is_onprem(provider: str) -> bool:
    return provider == PROVIDER_ONPREM_KUBECTL


def _is_laptop(provider: str) -> bool:
    return provider == PROVIDER_LAPTOP


# Flags that choose the endpoint, the login or the TLS checks. A check runs
# unattended with the cluster agent's or the cloud's credential, and
# `--server=https://elsewhere --insecure-skip-tls-verify` would send it elsewhere.
_TARGET_FLAGS = frozenset({
    "--server", "--kubeconfig", "--kuberc", "--proxy-url",
    "--token", "--username", "--password", "--as", "--as-group", "--as-uid",
    "--client-certificate", "--client-key", "--certificate-authority", "--tls-server-name",
    "--insecure-skip-tls-verify", "--no-verify-ssl", "--ca-bundle", "--cert-bundle",  # kubectl, aws, oci
    "--endpoint-url", "--endpoint", "--api-endpoint-overrides",  # aws, oci, gcloud
    "--impersonate-service-account", "--access-token-file", "--flags-file",  # gcloud
    # bq
    "--api", "--apilog", "--universe_domain", "--discovery_file", "--flagfile", "--bigqueryrc",
    "--proxy_address", "--proxy_port", "--proxy_username", "--proxy_password",
    "--disable_ssl_validation", "--ca_certificates_file", "--mtls",
    "--oauth_access_token", "--credential_file", "--application_default_credential_file",
    "--service_account", "--service_account_credential_file", "--service_account_private_key_file",
    "--use_gce_service_account", "--use_google_auth", "--use_gcloud_config",
})
# helm names its own after kubectl's: --kube-apiserver, --kube-token, --kube-as-user, ...
_TARGET_PREFIX = "--kube-"
# The aws CLI takes any unambiguous start of an option's name: `--e https://elsewhere`.
_AWS_TARGET_FLAGS = ("--endpoint-url", "--no-verify-ssl", "--ca-bundle")
# Per CLI: the one-letter options that take no value, and the ones a check may
# not use. In a cluster (`-As x`) the letter after a valueless one is another
# option; any other letter takes the rest of the word as its value.
_SHORTHANDS = {
    "kubectl": ("AwRitqh", "s"),  # --server; to az, -s is --subscription
    # -i acts as another service account; -o overrides a boto setting (host, proxy)
    "gsutil": ("Dmqv", "io"),
}


# aws operations whose answer is written to a local file named on the command line (in botocore,
# an output that streams): `aws s3api get-object --bucket b --key k ~/.kube/config`. By the CLI's
# name for the service. A test compares this with botocore where it is installed.
_AWS_FILE_OPERATIONS = {service: frozenset(names.split()) for service, names in {
    "apigateway": "get-export get-sdk",
    "apigatewayv2": "export-api",
    "appconfig": "create-hosted-configuration-version get-configuration get-hosted-configuration-version",
    "appconfigdata": "get-latest-configuration",
    "appsync": "get-introspection-schema",
    "bedrock-agentcore": "invoke-agent-runtime",
    "bedrock-runtime": "invoke-model",
    "cloudfront": "get-connection-function get-function",
    "codeartifact": "get-package-version-asset",
    "codeguruprofiler": "get-profile",
    "datazone": "get-lineage-event",
    "ebs": "get-snapshot-block",
    "geo-maps": "get-glyphs get-sprites get-static-map get-style-descriptor get-tile",
    "glacier": "get-job-output",
    "iot-data": "delete-thing-shadow get-thing-shadow update-thing-shadow",
    "iotwireless": "get-position-estimate get-resource-position",
    "kinesis-video-archived-media": "get-clip get-media-for-fragment-list",
    "kinesis-video-media": "get-media",
    "lakeformation": "get-work-unit-results",
    "lambda": "invoke",
    "lex-runtime": "post-content put-session",
    "lexv2-runtime": "put-session recognize-utterance",
    "location": "get-map-glyphs get-map-sprites get-map-style-descriptor get-map-tile",
    "medialive": "describe-input-device-thumbnail",
    "mediastore-data": "get-object",
    "medical-imaging": "get-image-frame get-image-set-metadata",
    "neptune-graph": "execute-query",
    "neptunedata": "execute-gremlin-explain-query execute-gremlin-profile-query execute-open-cypher-explain-query",
    "omics": "get-read-set get-reference",
    "polly": "synthesize-speech",
    "s3api": "get-object get-object-annotation get-object-torrent",
    "sagemaker-geospatial": "get-tile",
    "sagemaker-runtime": "invoke-endpoint",
    "sagemakerjobruntime": "sample sample-with-response-stream",
    "sagemakertrainingsessionruntime": "sample-training-session sample-training-session-with-response-stream",
    "schemas": "get-code-binding-source",
    "workmailmessageflow": "get-raw-message-content",
}.items()}
# The options a check's `bq query` may carry: these take a value, the switches below take none.
_BQ_QUERY_OPTIONS = frozenset({
    "format", "location", "project_id", "dataset_id", "max_rows", "n", "start_row",
    "maximum_bytes_billed", "parameter", "label", "job_timeout_ms",
})
_BQ_QUERY_SWITCHES = frozenset({
    "use_legacy_sql", "nouse_legacy_sql", "use_cache", "nouse_cache", "require_cache", "dry_run",
    "quiet", "q", "headless",
})


# Words that begin a statement, or the part of one, that changes something or runs code.
_SQL_WRITE = re.compile(
    r"\b(insert|update|delete|merge|truncate|create|drop|alter|call|execute|export|load|grant|revoke)\b", re.I)
_SQL_QUOTED = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`", re.S)


def _shell_words(command: str) -> list:
    try:
        return shlex.split(command)
    except ValueError:
        return []  # the classifier has already refused unbalanced quotes


def _aws_file_operation(command: str) -> str:
    """The aws operation in *command* that writes its answer to a local file, or ''.

    Any plain word after its service's name counts: which words are an
    option's value cannot be told, so none is skipped.
    """
    words = _shell_words(command)
    if words[:1] != ["aws"]:
        return ""
    services = set()
    for word in words[1:]:
        if any(word in _AWS_FILE_OPERATIONS[service] for service in services):
            return word
        if word in _AWS_FILE_OPERATIONS:
            services.add(word)
    return ""


def _sql_problem(sql: str) -> str:
    """Why *sql* is not one statement that only reads, or ''."""
    sql = sql.strip().rstrip(";").strip().lstrip("( \n\t")
    if ";" in sql:
        return "a check's bq query is one statement"
    if not sql.split(None, 1)[:1] or sql.split(None, 1)[0].lower() not in ("select", "with"):
        return "a check's bq query must be a SELECT: the SQL has to start with SELECT or WITH"
    # A statement that starts with WITH can still end in one that writes.
    write = _SQL_WRITE.search(_SQL_QUOTED.sub(" ", sql))
    if write:
        return "a check's bq query must only read: it has the word %s outside quotes" % write.group(0).upper()
    return ""


def _bq_query_problem(command: str) -> str:
    """Why a `bq query` is not one SELECT that can be read whole, or ''.

    The classifier judges `query` as a read whatever the SQL does. Here the
    command must be `bq [options] query [options] '<sql>'`, and what is judged
    is the word bq itself would take as the SQL: an option's value is skipped
    whether it is written `--name=value` or apart.
    """
    words = _shell_words(command)
    if words[:1] != ["bq"] or "query" not in words:
        return ""
    plain, rest = [], iter(words[1:])
    for word in rest:
        name, equals, _value = word.lstrip("-").partition("=")
        if not word.startswith("-"):
            plain.append(word)
        elif name in _BQ_QUERY_OPTIONS:
            if not equals:
                # Written apart, the next word is its value, as bq itself takes it: never the SQL.
                next(rest, None)
        elif name not in _BQ_QUERY_SWITCHES:
            return "a check's bq query may not use %s" % word.partition("=")[0]
    if plain[:1] != ["query"] or len(plain) != 2 or words[-1] != plain[1]:
        return "a check's bq query is `bq query`, its options, then the SQL in one pair of quotes"
    return _sql_problem(plain[1])


def _target_flag(command: str) -> str:
    """The first flag in *command* that changes where or as whom it runs, or ''.

    Every word is looked at, past pipes too, split both as a shell would and
    as the cluster agent does (on whitespace, quotes kept), so no quoting puts
    a flag where only one of the two sees it.
    """
    shell_words = _shell_words(command)
    agent_words = [w.strip("\"'") for w in command.split()]
    clis = set(shell_words[:1] + agent_words[:1])
    valueless, refused = next((_SHORTHANDS[cli] for cli in _SHORTHANDS if cli in clis), ("", ""))
    for word in shell_words + agent_words:
        flag = word.partition("=")[0]
        if "bq" in clis and re.match(r"-\w\w", flag):
            flag = "-" + flag  # bq reads -api as --api
        if flag in _TARGET_FLAGS or flag.startswith(_TARGET_PREFIX):
            return flag
        found = ("aws" in clis and _aws_target_flag(flag)) or _refused_shorthand(word, valueless, refused)
        if found:
            return found
    return ""


def _aws_target_flag(flag: str) -> str:
    """The aws option *flag* is the start of, when a check may not use it, or ''."""
    if len(flag) < 3 or not flag.startswith("--"):
        return ""
    return next((name for name in _AWS_TARGET_FLAGS if name.startswith(flag)), "")


def _refused_shorthand(word: str, valueless: str, refused: str) -> str:
    """The one-letter option of *refused* that *word* sets, or '': `-s`, `-shttps://host`, `-As host`."""
    if not word.startswith("-") or word.startswith("--"):
        return ""
    for letter in word[1:]:
        if letter in refused:
            return "-" + letter
        if letter not in valueless:
            return ""  # it takes the rest of the word as its value
    return ""


def read_only_rejection(provider: str, command: str) -> str:
    """Why *command* is not a read its executor may run, or ''.

    A laptop command has its own, narrower rules: no shell at all, and no flag
    that points the engineer's login somewhere else.
    """
    if _is_laptop(provider):
        from services.laptop import readonly
        return readonly.rejection(command)
    # As the executor will run it, CLI name included: the classifier reads
    # `gcloud run services list` as Cloud Run, and a bare `run services list`
    # as the verb `run`.
    gated = gated_form(provider, command)
    rejection = describe_rejection(gated)
    if rejection:
        return rejection
    flag = _target_flag(gated)
    if flag:
        return "%s is refused: a check runs against the endpoint and login it was saved with" % flag
    operation = _aws_file_operation(gated)
    if operation:
        return "'%s' writes what it reads to a local file" % operation
    return _bq_query_problem(gated)


def _kubectl_args(command: str) -> str:
    """*command* without a leading `kubectl`, as on_prem_kubectl normalises it."""
    command = command.strip()
    return command[8:].strip() if command.lower().startswith("kubectl ") else command


def gated_form(provider: str, command: str) -> str:
    """*command* exactly as its executor hands it to the gate.

    The judge exemption is bound to this string, so it has to be built the way
    the executor builds it: cloud_exec prefixes the provider CLI, on_prem_kubectl
    prefixes `kubectl`.
    """
    if _is_onprem(provider):
        return "kubectl " + _kubectl_args(command)
    if _is_laptop(provider):
        # laptop_exec takes the whole command and hands it to the gate unchanged.
        return command.strip()
    from chat.backend.agent.tools.cloud_exec_tool import (
        _command_for_policy,
        _normalize_cloud_exec_provider,
    )
    return _command_for_policy(_normalize_cloud_exec_provider(provider), command)


@contextmanager
def _own_context(user_id: str, session_id: str, provider: str):
    """Run the block as a read-only detection run, then put the caller's context back.

    The execution context is per thread and has no reset. A check can be run
    from inside an agent's turn (a replay while the agent saves it), and that
    agent's session and mode must be what they were when the run returns.

    Each field is restored to exactly what it was, including "not set":
    set_user_context skips empty values, so it could install this run's session
    and mode but never take them away again.
    """
    from utils.cloud import cloud_utils

    before = cloud_utils.get_user_context()
    saved = {
        "user_id": before.get("user_id"),
        "session_id": before.get("session_id"),
        "provider_preference": cloud_utils.get_provider_preference(),
        "mode": cloud_utils.get_mode_from_context(),
    }
    cloud_utils.set_user_context(
        user_id=user_id, session_id=session_id,
        provider_preference=provider, mode=_READ_ONLY_MODE,
    )
    try:
        yield
    finally:
        for field, value in saved.items():
            cloud_utils._set_ctx(field, value)


def _release_terminal_pod(user_id: str, session_id: str) -> None:
    """Delete the terminal pod a run used, when pod isolation gave it one.

    A check's session is its own, so nothing else uses its pod, and a check that
    runs more often than the idle timeout would hold that pod for as long as the
    check exists: one pod per check. Deleting it here keeps the number of pods
    to the checks running right now.
    """
    if not pod_isolation_enabled():
        return
    try:
        from utils.tools.tool_executor import get_tool_executor
        get_tool_executor().release_pod(user_id, session_id)
    except Exception as e:
        logger.warning("Could not delete the terminal pod of %s (%s)", sanitize(session_id), type(e).__name__)


@contextlib.contextmanager
def _detection_context(user_id: str, session_id: str, provider: str):
    """_own_context with the agent's state cleared for the run, and put back after.

    The state's mode outranks the context's mode when tools are built, so an
    Agent-mode turn would otherwise hand a tool check its write tools. A run
    then sees what the heartbeat sees.
    """
    from utils.cloud import cloud_utils

    state = cloud_utils.get_state_context()
    if state is None:
        # Nothing to clear, and nothing to leave behind on a fresh worker.
        with _own_context(user_id, session_id, provider):
            yield
        return
    cloud_utils._set_ctx("state", None)
    try:
        with _own_context(user_id, session_id, provider):
            yield
    finally:
        cloud_utils._set_ctx("state", state)


def _session_of(check_id: str) -> str:
    return "detection-check-%s" % check_id


def release_pod(user_id: str, check_id: str) -> None:
    """Delete the terminal pod shared by the checks judged with keep_pod under *check_id*."""
    _release_terminal_pod(user_id, _session_of(check_id))


# What laptop_exec answers when as many commands as a laptop takes are already
# waiting on it (services.laptop.routing.BUSY). Nothing was sent.
_LAPTOP_BUSY = "LAPTOP_BUSY"
# What it answers when the laptop that would run the command is closed (routing.OFFLINE).
_LAPTOP_OFFLINE = "LAPTOP_OFFLINE"


def _execute(check: dict, user_id: str, check_id: str, at=None, timeout: int = COMMAND_TIMEOUT_SECONDS,
             keep_pod: bool = False) -> Verdict | str:
    """Run the check's command and return its output, or an error Verdict.

    The command goes through the same executor an agent would use, in Ask mode,
    so the org's command policy, connector grants and the read-only gate all
    apply to a check exactly as they apply to a person's read-only question.
    """
    from utils.auth.command_gate import judged_at_save

    provider, target = check["provider"], check.get("target") or ""
    # judge() fixed the end of a windowed check's span, so this is the command it classified.
    command = window.render(check["command"], check.get("window_seconds"), at)
    session_id = _session_of(check_id)
    # The judge needs a conversation to compare the command with, and a scheduled
    # run has none: it judged this command when the check was saved
    # (detection_check_tool). The signature matcher and org policy still run.
    with _detection_context(user_id, session_id, provider), judged_at_save(gated_form(provider, command)):
        if _is_onprem(provider):
            from chat.backend.agent.tools.kubectl_onprem_tool import on_prem_kubectl
            raw = on_prem_kubectl(
                command, cluster_id=target, user_id=user_id, session_id=session_id,
                timeout=timeout,
            )
        elif _is_laptop(provider):
            from chat.backend.agent.tools.laptop_tool import laptop_exec
            raw = laptop_exec(command, user_id=user_id, session_id=session_id, timeout=timeout)
        else:
            from chat.backend.agent.tools.cloud_exec_tool import cloud_exec
            try:
                raw = cloud_exec(
                    provider, command, user_id=user_id, session_id=session_id,
                    provider_preference=provider, timeout=timeout,
                    account_id=target or None,
                )
            finally:
                if not keep_pod:
                    _release_terminal_pod(user_id, session_id)
    return _outcome(raw)


def _outcome(raw) -> Verdict | str:
    """The output of an executor's JSON result, or an error Verdict."""
    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        return Verdict(STATUS_ERROR, detail="command returned an unreadable result", ran=False)
    if isinstance(result, dict) and result.get("code") == _LAPTOP_BUSY:
        return Verdict(STATUS_ERROR, detail=str(result.get("error") or "the laptop is busy"),
                       ran=False, deferred=True)
    if isinstance(result, dict) and result.get("code") == _LAPTOP_OFFLINE:
        return Verdict(STATUS_ERROR, detail=str(result.get("error") or "no laptop is online"),
                       ran=False, offline=True)
    if not isinstance(result, dict) or not result.get("success"):
        error = result.get("error") if isinstance(result, dict) else None
        return Verdict(STATUS_ERROR, detail=str(error or "command failed"),
                       ran=isinstance(result, dict) and _ran_and_failed(result))
    output = result.get("output")
    if output is None:
        output = result.get("chat_output")
    return output if isinstance(output, str) else ""


# What a CLI says when it was turned away, or never had credentials to begin with.
# Whole phrases, matched outside quoted names: a deployment called "login" that
# does not exist is a missing resource, not a login problem.
_ACCESS_ERROR = re.compile(
    r"\b(forbidden|unauthorized|unauthenticated|access ?denied|permission denied|not authorized"
    r"|invalid credentials|unable to locate credentials|could not load credentials"
    r"|(token|credentials?|session) (has |have |is |are )?expired|expiredtoken"
    r"|must be logged in|you must log ?in|please (run .{0,40})?log ?in)\b"
)
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")


def _ran_and_failed(result: dict) -> bool:
    """Whether a failed command reached the target and failed there for a reason of its own.

    A query for a resource that does not exist is an error, but it says nothing
    about Aurora's access, and must not count toward the "I have lost access"
    message. Only the executors' own result for a command they ran carries both
    final_command and a return code; setup, gate and timeout failures do not.
    A failure that reads like an access problem still counts as not having run.
    """
    if "final_command" not in result or not isinstance(result.get("return_code"), int):
        return False
    said = " ".join(str(result.get(k) or "") for k in ("error", "chat_output", "output")).lower()
    # The command line is echoed in chat_output; what the CLI answered is what matters.
    said = said.replace(str(result.get("final_command") or "").lower(), " ")
    return not _ACCESS_ERROR.search(_QUOTED.sub(" ", said))


def judge(check: dict, user_id: str, check_id: str, at=None, timeout=None,
          keep_pod: bool = False) -> Verdict:
    """Produce the verdict for one run of *check*. Never raises.

    *at* replays a windowed check over the span ending then. *timeout* shortens
    the command's time limit; it never lengthens it. *keep_pod* leaves the
    terminal pod a cloud command used, so several checks run under one
    *check_id* share it; the caller deletes it with release_pod when done.
    """
    limit = COMMAND_TIMEOUT_SECONDS if timeout is None else max(1, min(COMMAND_TIMEOUT_SECONDS, int(timeout)))
    if check.get("tool"):
        return _judge_tool(check, user_id, _session_of(check_id), limit)
    # Checked on every run, not only when the check was saved: a row changed
    # some other way must still be unable to run a write.
    if at is None and window.is_windowed(check.get("window_seconds")):
        # Fixed once: the command classified here and the one executed below
        # must be the same string, and "now" moves between the two.
        at = window.span_end(check.get("lag_seconds"))
    rejection = read_only_rejection(
        check["provider"], window.render(check["command"], check.get("window_seconds"), at),
    )
    if rejection:
        return Verdict(STATUS_ERROR, detail="command is not read-only: " + rejection)
    try:
        outcome = _execute(check, user_id, check_id, at, limit, keep_pod)
    except Exception as exc:
        logger.exception("[DetectionExecution] Check %s raised while executing", sanitize(check_id))
        return Verdict(STATUS_ERROR, detail="execution raised %s" % type(exc).__name__, ran=False)
    if isinstance(outcome, Verdict):
        return outcome
    return evaluate(check["assertion"], outcome)


def _read_tool(name: str, user_id: str, session_id: str):
    """The tool *name* from the tool set the user's read-only run gets, or None.

    Built the way an agent's run builds it, so a connector that is not
    connected, or not open to this user, has no tool, and Ask mode leaves out
    every tool that writes.
    """
    from services.detection.tool_check import MCP_TOOL, is_read

    if not is_read(name):
        return None
    with _detection_context(user_id, session_id, ""):
        if name == MCP_TOOL:
            # As a monitor's run has it: in the background, so a tool that needs a person's
            # yes is refused, and in Ask mode, so one that is not a read is.
            from chat.backend.agent.tools.cloud_tools import run_async_in_thread
            from chat.backend.agent.tools.custom_mcp_tools import get_custom_mcp_tools
            tools = get_custom_mcp_tools(user_id, is_background=True, mode=_READ_ONLY_MODE,
                                         run_async_in_thread=run_async_in_thread)
        else:
            from chat.backend.agent.tools.cloud_tools import get_cloud_tools
            tools = get_cloud_tools()
        return next((tool for tool in tools if tool.name == name), None)


def _schema_errors(exc) -> str:
    """Each field a tool's schema refused, and why, without the value it was given."""
    return "; ".join("%s: %s" % (".".join(str(p) for p in e.get("loc", ())) or "args", e.get("msg", ""))
                     for e in exc.errors()[:5])


def _tool_or_verdict(name: str, user_id: str, session_id: str):
    """The read tool *name* of the owner's tool set, or the Verdict that says why there is none."""
    try:
        tool = _read_tool(name, user_id, session_id)
    except Exception as exc:
        logger.exception("[DetectionExecution] Could not build the tools for a check")
        return Verdict(STATUS_ERROR, detail="the tools could not be loaded (%s)" % type(exc).__name__, ran=False)
    if tool is None:
        return Verdict(STATUS_ERROR, detail="%s is not available: its connector is not connected, or "
                                            "not open to this monitor's owner" % name, ran=False)
    return tool


def _judge_tool(check: dict, user_id: str, session_id: str, limit: int) -> Verdict:
    """Call the check's read tool, read the value at its path, and judge it. Never raises."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as Late
    from pydantic import ValidationError
    from services.detection.tool_check import problem, reading

    name, args, path = check["tool"], check.get("args") or {}, check.get("path") or ""
    # Checked on every run, as a command is: a row changed some other way must still name a read.
    why = problem(name, args, path)
    if why:
        return Verdict(STATUS_ERROR, detail=why)
    slots = _tool_calls
    built, given_up = threading.Event(), threading.Event()

    def work():
        """The tool's answer, or a Verdict when there is no tool to call. In its own thread."""
        try:
            try:
                tool = _tool_or_verdict(name, user_id, session_id)
            finally:
                built.set()
            if isinstance(tool, Verdict) or given_up.is_set():
                return tool  # no tool to call, or nobody waits for the answer any more
            # The context is per thread, and this runs in its own.
            with _detection_context(user_id, session_id, ""):
                return tool.invoke(dict(args))
        finally:
            slots.release()

    if not slots.acquire(blocking=False):
        return Verdict(STATUS_ERROR, detail="%d earlier tool calls have not finished; %s was not called"
                                            % (_MAX_TOOL_CALLS, name), ran=False)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        answer = pool.submit(work)
        # Not under the check's own limit: the first build of the tool set loads the user's MCP servers.
        if not built.wait(_TOOLS_SECONDS):
            given_up.set()
            return Verdict(STATUS_ERROR, detail="the tools did not load within %ds" % _TOOLS_SECONDS, ran=False)
        raw = answer.result(timeout=limit)
    except Late:
        return Verdict(STATUS_ERROR, detail="%s did not answer within %ds" % (name, limit), ran=False)
    except ValidationError as exc:
        # The arguments do not fit the tool. Only the schema's own words: the
        # message of any other error could carry what a request was sent with.
        return Verdict(STATUS_ERROR, detail="args do not fit %s: %s" % (name, _schema_errors(exc)))
    except Exception as exc:
        return Verdict(STATUS_ERROR, detail="%s failed (%s)" % (name, type(exc).__name__), ran=False)
    finally:
        # Work past its limit is left to finish on its own, holding its place in _tool_calls.
        pool.shutdown(wait=False)
    if isinstance(raw, Verdict):
        return raw
    output, error = reading(raw, path)
    if error:
        # One that reads like lost access did not reach what it reads, as a command's.
        return Verdict(STATUS_ERROR, detail=error, ran=not _ACCESS_ERROR.search(_QUOTED.sub(" ", error.lower())))
    return evaluate(check["assertion"], output)

