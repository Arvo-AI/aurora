"""Drop-in replacement for subprocess.run() that executes in terminal pods.

This module provides a terminal_run() function that mimics subprocess.run() API
but executes commands in isolated terminal pods via kubectl exec.

Safety guardrails (signature matcher + LLM judge) run automatically unless
the caller passes ``trusted=True`` for known-safe internal operations.
"""

import logging
import os
from utils.terminal.isolation import pod_isolation_enabled
from utils.terminal.stdin_env import STDIN_ONLY, split_env
import re
import shlex
import subprocess
from typing import Optional, List, Union, Dict
from dataclasses import dataclass

from utils.cloud.cloud_utils import get_user_context
from utils.terminal.terminal_ssh_setup_local import ensure_local_ssh_keys

logger = logging.getLogger(__name__)


@dataclass
class CompletedProcess:
    """Mimics subprocess.CompletedProcess for compatibility."""
    args: Union[str, List[str]]
    returncode: int
    stdout: str
    stderr: str


def terminal_run(args: Union[str, List[str]], *, timeout: Optional[int] = None, **kwargs) -> CompletedProcess:
    """Run a command (see :func:`_terminal_run`), reporting it to the stall watchdog.

    The command enforces its own timeout, so while it runs a watched
    investigation is not stuck: a 20-minute query is waited for, not cancelled.
    """
    from utils.progress_watch import bounded_call

    if isinstance(args, str):
        program = args.split(None, 1)[0] if args.strip() else "command"
    else:
        program = str(args[0]) if args else "command"
    # Only the program name: arguments can carry identifiers or secrets.
    with bounded_call(timeout or 300, f"command '{os.path.basename(program)}'"):
        return _terminal_run(args, timeout=timeout, **kwargs)


def _terminal_run(
    args: Union[str, List[str]],
    *,
    capture_output: bool = False,
    text: bool = False,
    shell: bool = False,
    timeout: Optional[int] = None,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    trusted: bool = False,
    oauth_access_token: Optional[str] = None,
    **kwargs
) -> CompletedProcess:
    """
    Drop-in replacement for subprocess.run() that executes in terminal pods.
    
    Compatible with subprocess.run() API. Usage:
        Replace: subprocess.run(...) 
        With:    terminal_run(...)
    
    When ENABLE_POD_ISOLATION=false (local dev), uses subprocess.run() directly.
    When ENABLE_POD_ISOLATION=true (k8s prod), uses terminal pods for isolation.
    
    Args:
        args: Command and arguments (string or list)
        capture_output: If True, capture stdout/stderr
        text: If True, return text instead of bytes
        shell: If True, run command through shell
        timeout: Command timeout in seconds (default: 300)
        cwd: Working directory
        env: Environment variables to set
        trusted: If True, skip safety guardrail checks (for internal infra ops)
        oauth_access_token: Applied to the argv after the guardrail hash, so the
            token is never part of the command that gets hashed or logged
        **kwargs: Other subprocess.run() arguments
    
    Returns:
        CompletedProcess with returncode, stdout, stderr
    """
    # --- Safety guardrails ---
    if not trusted:
        blocked = _check_guardrails(args)
        if blocked is not None:
            return blocked
    # After the hash. The token must not be in the command that guardrails hash.
    clean_args = args
    args = _apply_oauth_access_token(args, oauth_access_token)
    # Check if pod isolation is enabled (default: true for security)
    # Only explicitly set to "false" for local development
    enable_pod_isolation = pod_isolation_enabled()
    
    if not enable_pod_isolation:
        # LOCAL DEV MODE: Use direct subprocess execution
        logger.debug("Pod isolation disabled, using direct subprocess execution")
        
        # Setup SSH keys locally if user context available
        try:
            context = get_user_context()
            if context and context.get('user_id'):
                ensure_local_ssh_keys(context['user_id'])
        except Exception as e:
            logger.warning(f"Failed to setup SSH keys in local dev mode: {e}")
        
        # Convert args to list if needed
        if isinstance(args, str):
            if shell:
                cmd = args
            else:
                cmd = shlex.split(args)
        else:
            cmd = args
        
        if env and STDIN_ONLY.intersection(env):
            # Same as in a pod: a command holding a secret gets no stdin to read.
            kwargs.setdefault("stdin", subprocess.DEVNULL)

        try:
            # Use subprocess.run() directly
            result = subprocess.run(
                cmd,
                capture_output=capture_output,
                text=text,
                shell=shell if isinstance(cmd, str) else False,
                timeout=timeout or 300,
                cwd=cwd,
                env=env,  # Use env directly (already contains PATH, HOME, etc.)
                **kwargs
            )
            
            return CompletedProcess(
                args=args,
                returncode=result.returncode,
                stdout=result.stdout if capture_output else "",
                stderr=result.stderr if capture_output else ""
            )
        except subprocess.TimeoutExpired as e:
            logger.error("Command timed out after %ss", timeout or 300)
            return CompletedProcess(
                args=args,
                returncode=124,  # Standard timeout exit code
                stdout=e.stdout.decode() if e.stdout else "",
                stderr=f"Command timed out after {timeout} seconds"
            )
        except Exception as e:
            logger.error(f"Subprocess execution failed: {e}")
            return CompletedProcess(
                args=args,
                returncode=127,
                stdout="",
                stderr=str(e)
            )
    
    # K8S PROD MODE: Use terminal pod execution
    logger.debug("Pod isolation enabled, using terminal pod execution")
    
    # Import here to avoid circular dependencies
    from utils.tools.tool_executor import get_tool_executor
    
    # Get user context
    try:
        context = get_user_context()
        user_id = context.get('user_id')
        session_id = context.get('session_id')
    except Exception as e:
        logger.error(f"Failed to get user context: {e}")
        raise RuntimeError(f"Cannot execute command without user context: {e}") from e
    
    # Require user context for terminal pod execution
    if not user_id or not session_id:
        logger.error(f"Missing user context: user_id={user_id}, session_id={session_id}")
        raise RuntimeError("Cannot execute command: user_id and session_id required for terminal pod isolation")
    
    # The pod runs the argv that carries the token. The log line does not.
    command = _command_string(args)
    loggable_command = _command_string(clean_args)
    
    # Get tool executor
    try:
        executor = get_tool_executor()
    except Exception as e:
        logger.error(f"Failed to get tool executor: {e}")
        raise RuntimeError(f"Cannot execute command: tool executor unavailable: {e}") from e
    
    # Setup environment variables if provided
    # A long-lived key in it goes over stdin, never into the command line.
    env, stdin_env = split_env(env or {})
    if env:
        env_setup_commands = []
        for key, value in env.items():
            # Escape value for shell
            escaped_value = value.replace("'", "'\"'\"'")
            env_setup_commands.append(f"export {key}='{escaped_value}'")

        # Prepend env setup to command
        command = '; '.join(env_setup_commands) + f'; {command}'

    # Redact known sensitive flags from the loggable command
    redacted_command = re.sub(r'(--password\s+)\S+', r'\1[REDACTED]', loggable_command)
    redacted_command = re.sub(
        r'(--oauth_access_token(?:=|\s+))\S+',
        r'\1[REDACTED]',
        redacted_command,
    )

    # Execute command in terminal pod
    logger.info(f"Executing command in terminal pod for user {user_id}, session {session_id}: {redacted_command[:100]}")
    # Passed only when there is something to send, so every other caller's
    # exec is exactly what it was before the stdin channel existed.
    stdin_kwargs = {"stdin_env": stdin_env} if stdin_env else {}
    try:
        returncode, stdout, stderr = executor.execute_command(
            user_id=user_id,
            session_id=session_id,
            command=command,
            timeout=timeout or 300,
            working_dir=cwd,
            **stdin_kwargs
        )
    except Exception as e:
        logger.error(f"Terminal pod execution failed for user {user_id}, session {session_id}: {e}")
        raise RuntimeError(f"Command execution failed in terminal pod: {e}") from e
    
    # Log execution result
    if returncode != 0:
        logger.warning(f"Command exited with code {returncode} (user={user_id}, session={session_id}): {stderr[:200]}")
    
    # Return subprocess-compatible result
    return CompletedProcess(
        args=args,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr
    )


def _command_string(args: Union[str, List[str]]) -> str:
    if isinstance(args, list):
        if len(args) >= 3 and args[0] == "bash" and args[1] == "-c":
            return f"bash -c {shlex.quote(str(args[2]))}"
        return " ".join(shlex.quote(str(arg)) for arg in args)
    return str(args)


def _apply_oauth_access_token(args: Union[str, List[str]], token: Optional[str]):
    """Insert --oauth_access_token after the hash, never before it."""
    if not token:
        return args
    flag = f"--oauth_access_token={token}"
    if isinstance(args, str):
        if "--oauth_access_token" in args:
            return args
        head, _, tail = args.partition(" ")
        return f"{head} {flag}" if not tail else f"{head} {flag} {tail}"
    argv = list(args)
    rendered = [str(a) for a in argv]
    if any(a == "--oauth_access_token" or a.startswith("--oauth_access_token=") for a in rendered):
        return argv
    insert_at = 1
    if insert_at < len(rendered) and rendered[insert_at].startswith("--project_id"):
        insert_at += 1
    argv.insert(insert_at, flag)
    return argv


def _check_guardrails(args: Union[str, List[str]]) -> Optional[CompletedProcess]:
    """Run signature check + LLM judge. Returns CompletedProcess if blocked, else None."""
    from utils.security.command_safety import evaluate_command

    cmd = args if isinstance(args, str) else shlex.join(str(a) for a in args)

    # Agent-path short-circuit: command_gate ran the same signature+judge check
    # moments ago for this exact command. Skipping avoids a second LLM call
    # (cheap but not cached) and eliminates the small risk of a divergent
    # verdict on the second run. Direct callers (no contextvar set) still
    # execute the full check and fail closed as before.
    try:
        from utils.auth.command_gate import guardrails_approved_hash
        import hashlib
        approved = guardrails_approved_hash()
        if approved and approved == hashlib.sha256(cmd.encode("utf-8", errors="replace")).hexdigest():
            return None
    except Exception:
        logger.debug("[Guardrails] command_gate bypass unavailable", exc_info=True)

    uid, sid = None, None
    try:
        ctx = get_user_context()
        uid, sid = ctx.get("user_id"), ctx.get("session_id")
    except Exception:
        logger.debug("[Guardrails] user context unavailable; proceeding without it", exc_info=True)

    decision = evaluate_command(cmd, tool="terminal_run", user_id=uid, session_id=sid)
    if not decision.blocked:
        return None
    return CompletedProcess(
        args=args, returncode=126, stdout="",
        stderr=f"Blocked by safety guardrail: {decision.reason}",
    )
