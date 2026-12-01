"""Agent tools for an org whose access is an engineer's laptop.

`laptop_exec` runs one read-only command on a connected laptop, with the login
the engineer already has, and returns the output. `get_laptop_tools` says which
programs, profiles and clusters those laptops have. Same shape as
`get_connected_clusters` then `on_prem_kubectl`: discover, then call.
"""

import json
import logging
import shlex
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

PROVIDER = "laptop"
DEFAULT_TIMEOUT_SECONDS = 60
# Enough for a long log tail; the agent is told when it was cut.
_MAX_OUTPUT_CHARS = 60_000


class LaptopExecArgs(BaseModel):
    command: str = Field(description=(
        "One read-only command, written in full with its program name, for example "
        "`aws ecs describe-services --cluster prod --services api --profile work`, "
        "`kubectl get pods -n checkout --context prod` or `gh run list --repo org/repo --limit 5`. "
        "No pipes, chaining or redirection: it runs with no shell. Shape the output with the "
        "program's own flags (--query, -o jsonpath, --json, --jq)."
    ))
    timeout: Optional[int] = Field(default=None, description="Seconds to wait, at most 120. Default 60.")


class GetLaptopToolsArgs(BaseModel):
    """No required args -- reads from user context."""
    pass


def _refusal(command: str, error: str, code: str) -> str:
    return json.dumps({
        "success": False,
        "error": error,
        "code": code,
        "chat_output": "$ %s\n%s" % (command, error),
        "command": command,
        "return_code": 1,
        "provider": PROVIDER,
    })


def _org_of(user_id: str) -> Optional[str]:
    from utils.auth.stateless_auth import resolve_org_id
    try:
        return resolve_org_id(user_id)
    except Exception:
        logger.debug("laptop tool: could not resolve the org of a user", exc_info=True)
        return None


def is_laptop_connected(user_id: str) -> bool:
    """Whether the org has a laptop that can run something for Aurora.

    True while the laptop is closed too: the agent keeps its laptop tools and
    is told the laptop is offline when it calls one, instead of losing the
    tools between two turns.
    """
    if not user_id:
        return False
    try:
        from services.laptop import runner_enabled
        from services.laptop.routing import has_usable_install
        from services.laptop.store import org_installs

        if not runner_enabled():
            return False
        org_id = _org_of(user_id)
        return bool(org_id) and has_usable_install(org_installs(user_id, org_id))
    except Exception:
        logger.debug("laptop connection check failed for user %s", user_id)
        return False


def _describe(install, live: set) -> Dict[str, Any]:
    from services.laptop.routing import runnable_tools, scoped_accounts

    inventory = install.inventory if isinstance(install.inventory, dict) else {}
    runnable = runnable_tools(inventory)
    programs = []
    for program, tool in sorted(runnable.items()):
        programs.append({
            "program": program,
            "version": tool.get("version"),
            "signed_in": tool.get("signed_in"),
            # The names to pass to --profile / --context / --hostname.
            "in_scope": [
                {k: v for k, v in account.items() if k != "in_scope" and v not in (None, "")}
                for account in scoped_accounts(tool)
            ],
            # For gh: the repository owners it may read ('all' when unlimited).
            **({"limits": tool["scope"]} if isinstance(tool.get("scope"), dict) else {}),
        })
    found_only = sorted({
        str(tool.get("label") or tool.get("id"))
        for tool in inventory.get("tools") or []
        if isinstance(tool, dict) and not tool.get("runnable") and tool.get("id")
    })
    hinted = sorted({
        str(hint.get("tool"))
        for key in ("env_hints", "config_hints", "mcp_servers")
        for hint in inventory.get(key) or []
        if isinstance(hint, dict) and hint.get("tool")
    } - set(runnable))
    return {
        "name": install.name or "laptop",
        "online": install.id in live,
        "last_seen": install.last_seen_at.isoformat() if install.last_seen_at else None,
        "programs": programs,
        "found_but_not_run": found_only,
        "also_configured": hinted,
        "repository": inventory.get("repo") or None,
    }


def get_laptop_tools(**kwargs) -> str:
    """Return the connected laptops and what each can run for Aurora."""
    user_id = kwargs.get("user_id")
    if not user_id:
        return json.dumps({"error": "No user context available"})
    try:
        from services.laptop import channel
        from services.laptop.store import org_installs

        org_id = _org_of(user_id)
        installs = org_installs(user_id, org_id) if org_id else []
        if not installs:
            return json.dumps({"laptops": [], "message": "No laptop is connected."})
        live = channel.live_ids(install.id for install in installs)
        return json.dumps({
            "laptops": [_describe(install, live) for install in installs],
            "how_to_use": (
                "Run a program from 'programs' with laptop_exec, writing the whole command. "
                "When a program lists more than one name under 'in_scope', say which one with "
                "--profile (aws), --context (kubectl) or --hostname (gh). Only read-only commands "
                "run. 'found_but_not_run' and 'also_configured' are tools the engineer has that "
                "Aurora does not run yet: mention them when they would have helped."
            ),
        })
    except Exception as exc:
        logger.exception("Error listing laptop tools")
        return json.dumps({"error": "Failed to list laptop tools: %s" % type(exc).__name__})


def _shape(command: str, result: Dict[str, Any]) -> str:
    refused = result.get("refused")
    if refused:
        return _refusal(command, "the laptop refused this command: %s" % refused, "LAPTOP_REFUSED")
    stdout = (result.get("stdout") or "").strip()
    stderr = (result.get("stderr") or "").strip()
    exit_code = result.get("exit_code")
    if result.get("timed_out"):
        return _refusal(command, "the command timed out on the laptop", "LAPTOP_TIMEOUT")
    success = exit_code == 0
    response: Dict[str, Any] = {
        "success": success,
        "command": command,
        "final_command": command,
        "return_code": exit_code if isinstance(exit_code, int) else 1,
        "provider": PROVIDER,
    }
    body = stdout if success else (stderr or stdout)
    cut = len(body) > _MAX_OUTPUT_CHARS or bool(result.get("truncated"))
    body = body[:_MAX_OUTPUT_CHARS]
    if cut:
        body += "\n[output cut: narrow the command with the program's own filters]"
    if success:
        response["output"] = body
        response["chat_output"] = "$ %s\n%s" % (command, body or "(no output)")
    else:
        error = body or "exit code %s" % exit_code
        response["error"] = error
        response["chat_output"] = "$ %s\nError: %s" % (command, error)
    return json.dumps(response)


def laptop_exec(
    command: str,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    timeout: Optional[int] = None,
    **_kwargs,
) -> str:
    """Run one read-only command on a connected laptop and return its output as JSON."""
    command = (command or "").strip()
    if not user_id:
        return _refusal(command, "User context required", "NO_USER")

    from services.laptop import readonly, routing

    # Read-only in every mode: the laptop acts with a person's own login.
    rejection = readonly.rejection(command)
    if rejection:
        return _refusal(command, "Laptop commands are read-only. Refused: %s" % rejection,
                        "READ_ONLY")

    # Unified gate: signature + org policy + LLM judge + HITL (foreground).
    from utils.auth.command_gate import gate_command
    gate = gate_command(user_id=user_id, tool_name="laptop_exec", command=command)
    if not gate.allowed:
        logger.warning("laptop_exec blocked for user %s (%s): %s",
                       user_id, gate.code, gate.block_reason[:200])
        return _refusal(command, gate.block_reason, gate.code)

    from utils.auth.connector_access import denial_text, may_use
    if not may_use(user_id, PROVIDER, ""):
        return _refusal(command, denial_text(user_id, PROVIDER), "CONNECTOR_DENIED")

    org_id = _org_of(user_id)
    if not org_id:
        return _refusal(command, "No organization for this user", "NO_ORG")
    argv: List[str] = shlex.split(command)
    route = routing.pick(user_id, org_id, argv)
    if route.install is None:
        return _refusal(command, route.reason, route.code)

    from services.laptop import channel
    try:
        result = channel.dispatch(route.install.id, argv, timeout or DEFAULT_TIMEOUT_SECONDS)
    except channel.LaptopTimeout as exc:
        return _refusal(command, str(exc), "LAPTOP_TIMEOUT")
    except channel.LaptopUnavailable as exc:
        return _refusal(command, str(exc), routing.OFFLINE)
    except Exception as exc:
        logger.exception("laptop_exec failed to reach a laptop")
        return _refusal(command, "Internal error: %s" % type(exc).__name__, "INTERNAL")
    return _shape(command, result)
