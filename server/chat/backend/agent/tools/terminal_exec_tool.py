"""General-purpose terminal execution tool.

Provides direct terminal pod access for operations not covered by specialized tools.
"""

import json
import logging
import os
import re
import shlex
from typing import Optional, Dict
from utils.terminal.terminal_run import terminal_run
from . import cloud_exec_tool

cloud_exec = cloud_exec_tool.cloud_exec
_ISOLATED_HOME = getattr(cloud_exec_tool, "_ISOLATED_HOME", os.path.expanduser("~"))
from .iac_tool import run_iac_tool
from utils.terminal.isolation import SAFE_ENV_KEYS as _SAFE_ENV_KEYS, terminal_environment as _build_sanitized_env

logger = logging.getLogger(__name__)


def _has_shell_metacharacters(command: str) -> bool:
    """Return True if the command includes shell syntax that requires a real shell."""
    patterns = [
        "|", "||", "&&", ";", "$(", "`",
        " 2>", "2>&1", " > ", " >> ", " < ", " & "
    ]
    return any(pat in command for pat in patterns) or command.lstrip().startswith((">", "2>", ">>", "<"))


def _glued_value(raw: str, token: str) -> str:
    """The value of `-p22` or `"-p$PORT"` as typed, so the shell still expands it."""
    if raw.startswith(token[:2]):
        return raw[2:]
    if raw.startswith('"' + token[:2]):
        return '"' + raw[3:]
    return shlex.quote(token[2:])


def _transform_ssh_jump_to_proxy(command: str) -> str:
    """
    Transform SSH -J commands to ProxyCommand for proper key propagation.

    The -J (ProxyJump) flag has no mechanism to pass -i (identity file) to the
    jump host connection. This causes authentication failures when using managed
    SSH keys. Converting to ProxyCommand allows explicit -i specification for
    both the bastion and target connections.

    Example:
        Input:  ssh -i ~/.ssh/key -J user@bastion user@target "cmd"
        Output: ssh -i ~/.ssh/key -o ProxyCommand="ssh -i ~/.ssh/key -W %h:%p user@bastion -p 22" user@target "cmd"
    """
    # Only process ssh commands
    if not command.strip().startswith('ssh '):
        return command

    # Check for -J flag (case sensitive - SSH uses -J not -j)
    if ' -J ' not in command:
        # Also check for -Jvalue format (no space)
        if not re.search(r'-J\S', command):
            return command

    try:
        shlex.split(command)
    except ValueError:
        return command  # Can't parse, return as-is

    # Words as the caller typed them, quotes included. The result is run by a
    # shell again, so a word rebuilt without its quotes could end the ssh
    # command and start another one (`ssh -J b t "uptime; id"`).
    words = list(re.finditer(
        r"""(?:[^\s"'\\]|\\.|"(?:\\.|[^"\\])*"|'[^']*')+""", command, re.DOTALL))
    raw = [word.group() for word in words]
    tokens = [shlex.split(word)[0] for word in raw]

    if not tokens or tokens[0] != 'ssh':
        return command

    # Extract components
    identity_file = None
    jump_spec = None
    target_port = None
    other_options = []
    target = None
    rest = ""

    i = 1
    while i < len(tokens):
        tok = tokens[i]

        # -i <keyfile>
        if tok == '-i' and i + 1 < len(tokens):
            identity_file = raw[i + 1]
            i += 2
            continue
        if tok.startswith('-i') and len(tok) > 2:
            identity_file = _glued_value(raw[i], tok)
            i += 1
            continue

        # -J <jump_spec>
        if tok == '-J' and i + 1 < len(tokens):
            jump_spec = tokens[i + 1]
            i += 2
            continue
        if tok.startswith('-J') and len(tok) > 2:
            jump_spec = tok[2:]
            i += 1
            continue

        # -p <port>
        if tok == '-p' and i + 1 < len(tokens):
            target_port = raw[i + 1]
            i += 2
            continue
        if tok.startswith('-p') and len(tok) > 2:
            target_port = _glued_value(raw[i], tok)
            i += 1
            continue

        # Other -o options (preserve them)
        if tok == '-o' and i + 1 < len(tokens):
            other_options.extend(['-o', raw[i + 1]])
            i += 2
            continue
        if tok.startswith('-o'):
            other_options.append(raw[i])
            i += 1
            continue

        # Skip other flags (single letter options)
        if tok.startswith('-') and len(tok) == 2:
            other_options.append(raw[i])
            i += 1
            continue

        # First non-option is target
        if target is None:
            target = raw[i]
            # Everything after target is the remote command, exactly as typed.
            rest = command[words[i].end():]
            break

        i += 1

    # If no -J found or missing required parts, return original
    if not jump_spec or not target:
        return command

    # Parse jump spec: [user@]host[:port]
    jump_user = None
    jump_host = jump_spec
    jump_port = "22"

    if '@' in jump_spec:
        jump_user, jump_host = jump_spec.split('@', 1)
    if ':' in jump_host:
        jump_host, jump_port = jump_host.rsplit(':', 1)

    # `-J` is spliced into a shell-parsed ProxyCommand. A value that is not a
    # host stays as `-J`, which OpenSSH does not pass through a shell.
    from utils.security.read_only_classifier import jump_target_is_host
    if not jump_target_is_host(jump_spec) or not jump_port.isdigit():
        return command

    # The key's path also goes inside the double-quoted ProxyCommand, which a
    # second shell reads, so a path that is not plain is quoted for both.
    # A variable is left for that second shell to expand, inside double quotes, so
    # it reads the value once and as text. ssh passes its environment on.
    proxy_identity = identity_file
    unquoted = (identity_file or "").replace('"', "")
    without_variables = re.sub(r"\$(?:\w+|\{\w+\})", "", unquoted)
    if re.fullmatch(r"[A-Za-z0-9_./~@%+:,=-]+", unquoted):
        proxy_identity = unquoted
    elif identity_file and re.fullmatch(r"[A-Za-z0-9_./~@%+:,= -]*", without_variables):
        proxy_identity = '\\"' + unquoted.replace("$", "\\$") + '\\"'
    elif identity_file:
        proxy_identity = re.sub(r'([\\"$`])', r'\\\1', shlex.quote(shlex.split(identity_file)[0]))

    # Build ProxyCommand
    proxy_parts = ["ssh"]
    if identity_file:
        proxy_parts.extend(["-i", proxy_identity])
    proxy_parts.extend(["-o", "StrictHostKeyChecking=no"])
    proxy_parts.extend(["-o", "UserKnownHostsFile=/dev/null"])
    proxy_parts.append("-W %h:%p")
    dest = f"{jump_user}@{jump_host}" if jump_user else jump_host
    proxy_parts.append(shlex.quote(dest))
    proxy_parts.extend(["-p", shlex.quote(jump_port)])

    proxy_cmd = " ".join(proxy_parts)

    # Build final command
    final_parts = ["ssh"]
    if identity_file:
        final_parts.extend(["-i", identity_file])
    final_parts.extend(["-o", f'ProxyCommand="{proxy_cmd}"'])
    final_parts.extend(other_options)
    if target_port:
        final_parts.extend(["-p", target_port])
    final_parts.append(target)

    return " ".join(final_parts) + rest


def terminal_exec(
    command: str,
    working_dir: Optional[str] = None,
    timeout: Optional[int] = None,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """
    Execute an arbitrary command in the terminal pod.
    
    Use this tool for operations not covered by cloud_exec or iac_tool:
    - File operations (cat, echo, sed, grep, etc.)
    - Arbitrary Terraform commands (import, taint, workspace, etc.)
    - Other IaC tools (pulumi, helm, ansible, etc.)
    - Development tools (git, npm, pip, make, etc.)
    
    Args:
        command: Shell command to execute
        working_dir: Working directory (default: current directory)
        timeout: Command timeout in seconds (default: 300)
        user_id: User context (auto-injected by framework)
        session_id: Session context (auto-injected by framework)
    
    Returns:
        JSON string with execution results (success, stdout, stderr, returncode)
    """
    
    if not user_id or not session_id:
        logger.error("terminal_exec: user_id and session_id are required")
        return json.dumps({
            "success": False,
            "error": "User context is required but not available"
        })
    
    if not command or not command.strip():
        return json.dumps({
            "success": False,
            "error": "Command cannot be empty"
        })

    # Allow users to force shell execution via prefix (bypass routing)
    force_shell = False
    if command.lower().startswith("sh:"):
        force_shell = True
        command = command.split(":", 1)[1].lstrip()
    elif command.lower().startswith("shell:"):
        force_shell = True
        command = command.split(":", 1)[1].lstrip()

    # Transform SSH -J to ProxyCommand for proper key propagation
    # The -J flag doesn't propagate -i (identity file) to the jump host
    if command.strip().startswith('ssh '):
        original_command = command
        command = _transform_ssh_jump_to_proxy(command)
        if command != original_command:
            logger.info(f"[SSH] Transformed -J to ProxyCommand: {command[:150]}")

    # Ask mode runs a recognised read, or an ssh command the org marked
    # read-only. scp/sftp copy files and stay refused.
    # A client later in the line (`true && ssh host reboot`, `sudo ssh`)
    # has to hit the same check as one in the first token.
    from utils.auth.command_policy import ask_mode_overlap_note, ask_mode_permits
    from utils.security.read_only_classifier import (
        COMMAND_WRAPPERS,
        analyze_segment,
        describe_rejection,
        has_substitution,
        is_read_only_command,
        split_segments,
    )
    ssh_clients = ("ssh", "scp", "sftp")
    # `sh -c 'ssh host reboot'` hides the client in the -c script.
    interpreters = frozenset({"sh", "bash", "dash", "ksh", "zsh", "ash"})
    program = command.lstrip().split(None, 1)[0].rsplit("/", 1)[-1].lower() if command.lstrip() else ""
    segments = split_segments(command)

    def _interpreter_script(segment: list) -> str:
        i = 0
        while i < len(segment) and "=" in segment[i] and not segment[i].startswith("-"):
            i += 1
        if i >= len(segment):
            return ""
        exe = segment[i].rsplit("/", 1)[-1].lower()
        if exe not in interpreters:
            return ""
        i += 1
        while i < len(segment):
            tok = segment[i]
            # `-c` and `--command` take the script as the next token.
            if tok in ("-c", "--command"):
                return segment[i + 1] if i + 1 < len(segment) else ""
            # `-lc` is login plus -c. A glued `-cCMD` keeps the script on this token.
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                glued = tok.split("c", 1)[1]
                if glued:
                    return glued
                return segment[i + 1] if i + 1 < len(segment) else ""
            i += 1
        return ""

    def _script_after_wrapper(segment: list) -> str:
        for i, tok in enumerate(segment):
            if tok.rsplit("/", 1)[-1].lower() in interpreters:
                return _interpreter_script(segment[i:])
        return ""

    def _segment_runs_ssh(segment: list, depth: int = 0) -> bool:
        # Still uninspected past this cap, so it is not proof that no ssh runs.
        if depth > 4:
            return True
        facts = analyze_segment(segment)
        if facts.executable in ssh_clients:
            return True
        # `command` is a shell builtin that runs its next argument. It hides
        # `command ssh` the same way `sudo ssh` does.
        wrappers = COMMAND_WRAPPERS | {"command"}
        # `sudo ssh` / `timeout 5 ssh` hide the client in the wrapper's arguments.
        if facts.executable in wrappers and any(
            tok.rsplit("/", 1)[-1].lower() in ssh_clients for tok in segment
        ):
            return True
        script = _interpreter_script(segment)
        # `env sh -c 'ssh ...'` starts with the wrapper, not the shell.
        if not script and facts.executable in wrappers:
            script = _script_after_wrapper(segment)
        if not script:
            return False
        nested = split_segments(script)
        # Unbalanced quotes refuse to split. A bare token named ssh is still a client.
        if nested is None:
            return any(
                tok.strip("\"'`").rsplit("/", 1)[-1].lower() in ssh_clients
                for tok in script.split()
            )
        return any(_segment_runs_ssh(part, depth + 1) for part in nested)

    if segments is None:
        # A redirect refuses to split, which would hide `echo x > f && ssh`.
        has_ssh_client = program in ssh_clients or any(
            tok.strip("\"'`").rsplit("/", 1)[-1].lower() in ssh_clients
            for tok in command.split()
        )
    else:
        has_ssh_client = program in ssh_clients or any(
            _segment_runs_ssh(segment) for segment in segments
        )
    # `echo "$(ssh host reboot)"` runs a client the segments show as quoted text.
    if not has_ssh_client and has_substitution(command):
        has_ssh_client = bool(re.search(r"(?<![\w.-])(?:ssh|scp|sftp)(?![\w.-])", command))
    if has_ssh_client:
        from utils.cloud.cloud_utils import get_mode_from_context
        mode = get_mode_from_context()
        if (mode or "").strip().lower() == "ask":
            from chat.backend.agent.access.mode_access_controller import ModeAccessController
            allowed, message = ModeAccessController.ensure_cloud_command_allowed(
                mode, ask_mode_permits(user_id, command, shell=True), command,
                describe_rejection(command)
                or "it runs another command inside $(...) or backticks; run that one first and use its result",
            )
            if not allowed:
                # The classifier only says there is no read verb. Name the deny rule that beat an allow.
                note = ask_mode_overlap_note(user_id, command)
                if note:
                    message = f"{message} {note}"
                logger.info("Ask mode refused ssh client because it is not a read")
                return json.dumps({
                    "success": False,
                    "error": message,
                    "code": "READ_ONLY_MODE",
                })

    # ROUTING: Check if command should be handled by specialized tools
    cmd_lower = command.lower().strip()
    has_shell_syntax = _has_shell_metacharacters(command)
    allow_routing = not force_shell and not has_shell_syntax

    from utils.auth import waiting_yes
    if waiting_yes.on() and re.search(r"(^|[;&|(]\s*)(\w+=\S*\s+)*(terraform|tofu)\s[^|;&]*\b(apply|destroy)\b", cmd_lower):
        # iac_tool asks with its plan: asked here too, the YES would be for less than that plan.
        if allow_routing and re.fullmatch(r"terraform\s+(apply|destroy)(\s+--?(auto-approve|input=false))*", cmd_lower):
            return run_iac_tool(action=cmd_lower.split()[1], directory=working_dir or "", user_id=user_id, session_id=session_id)
        # iac_tool would drop -target or -var, and any other way there is no plan to show.
        return json.dumps({"success": False, "code": "USE_IAC_TOOL", "error": "Not run: use iac_tool with the directory, so that "
                           "they see the plan first. It plans everything in it; with other options it has to be done in Aurora."})

    # Unified gate: signature + org policy + LLM judge + HITL (foreground).
    from utils.auth.command_gate import gate_command
    gate = gate_command(user_id=user_id, tool_name="terminal_exec", command=command)
    if not gate.allowed:
        logger.warning("terminal_exec blocked for user %s (%s): %s",
                       user_id, gate.code, gate.block_reason[:200])
        return json.dumps({
            "success": False,
            "error": gate.block_reason,
            "code": gate.code,
        })

    # Define routing table for cloud commands
    # Provider=None means "use user's provider preference" (for kubectl which works with any cloud)
    CLOUD_ROUTES = [
        ('gcloud ', lambda cmd: ('gcp', cmd[7:])),
        ('gsutil ', lambda cmd: ('gcp', cmd)),
        ('bq ', lambda cmd: ('gcp', cmd)),
        ('kubectl ', lambda cmd: (None, cmd)),  # Inherit user's provider (aurora/gcp/aws/azure)
        ('aws ', lambda cmd: ('aws', cmd[4:])),
        ('az ', lambda cmd: ('azure', cmd[3:])),
    ]
    
    # Route cloud commands to cloud_exec
    if allow_routing:
        for prefix, route_fn in CLOUD_ROUTES:
            if cmd_lower.startswith(prefix):
                provider, transformed_cmd = route_fn(command)
                # If provider is None, get user's provider preference
                if provider is None:
                    from utils.cloud.cloud_utils import get_provider_preference
                    prefs = get_provider_preference()
                    provider = prefs[0] if prefs else 'gcp'  # Default to gcp if no preference
                logger.info(f"[ROUTE] Routing to cloud_exec ({provider}): {command[:60]}")
                return cloud_exec(provider, transformed_cmd, user_id, session_id, timeout=timeout)
    
    # Route terraform workflows to iac_tool
    if allow_routing and cmd_lower.startswith('terraform '):
        parts = cmd_lower.split(maxsplit=2)
        if len(parts) >= 2:
            op = parts[1]
            if op in ['fmt', 'validate', 'refresh', 'plan', 'apply', 'destroy']:
                logger.info(f"[ROUTE] Routing to iac_tool ({op}): {command[:60]}")
                return run_iac_tool(action=op, directory=working_dir or "", user_id=user_id, session_id=session_id)
            if op == 'output':
                logger.info(f"[ROUTE] Routing to iac_tool (outputs): {command[:60]}")
                return run_iac_tool(action='outputs', directory=working_dir or "", user_id=user_id, session_id=session_id)
            if op == 'state' and len(parts) >= 3:
                subcmd = parts[2].split()[0]
                if subcmd in ['list', 'show', 'pull']:
                    logger.info(f"[ROUTE] Routing to iac_tool (state_{subcmd}): {command[:60]}")
                    return run_iac_tool(action=f'state_{subcmd}', directory=working_dir or "", user_id=user_id, session_id=session_id)
    
    try:
        logger.info("Executing terminal command for user %s: %s", user_id, command[:100])
        
        sanitized_env = _build_sanitized_env()
        
        result = terminal_run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout or 60,  # 60s default timeout
            cwd=working_dir,  # None uses current directory (works for both local & K8s)
            env=sanitized_env
        )
        
        success = result.returncode == 0
        output = result.stdout if success else (result.stderr or result.stdout)
        
        # Truncate large outputs (1MB limit)
        MAX_OUTPUT = 1_000_000
        if len(output) > MAX_OUTPUT:
            output = output[:MAX_OUTPUT] + f"\n\n[Output truncated - exceeded {MAX_OUTPUT} bytes]"
        
        # Match cloud_exec format for consistent frontend parsing
        response = {
            "success": success,
            "command": command,
            "final_command": command,
            "return_code": result.returncode,
            "chat_output": output,
            "working_dir": working_dir or _ISOLATED_HOME,
            "provider": "terminal"
        }
        
        if not success:
            logger.warning(
                "Terminal command failed (exit code %s): %s",
                result.returncode, command[:100]
            )
        
        return json.dumps(response, indent=2)
    
    except Exception as e:
        logger.error("Error executing terminal command: %s", e)
        return json.dumps({
            "success": False,
            "error": f"Command execution failed: {str(e)}",
            "command": command,
            "final_command": command,
            "provider": "terminal"
        })