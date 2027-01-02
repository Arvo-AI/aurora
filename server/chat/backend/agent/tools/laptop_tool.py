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
        "`kubectl get pods -n checkout --context prod`, `gh run list --repo org/repo --limit 5`, "
        "`gcloud run services list --region=us-central1` (every gcloud flag as --name=value) or "
        "`az vm list -g prod-rg`. For a tool listed under 'apis' by get_laptop_tools, one of its "
        "listed requests: `api datadog GET /api/v1/monitor?group_states=alert`, with "
        "`--data '<JSON>'` after it for a search. "
        "No pipes, chaining or redirection: it runs with no shell. Shape the output with the "
        "program's own flags (--query, -o jsonpath=..., --json, --jq, --format). Put the command words "
        "first, and write each one-letter flag by itself with its value as the next word "
        "(-n kube-system, -o json, -R org/repo)."
    ))
    timeout: Optional[int] = Field(default=None, description="Seconds to wait, at most 120. Default 60.")


class GetLaptopToolsArgs(BaseModel):
    """No required args -- reads from user context."""
    pass


def _refusal(command: str, error: str, code: str, laptop: Optional[Dict[str, Any]] = None) -> str:
    return json.dumps({
        "success": False,
        "error": error,
        "code": code,
        # Before the output, so that it survives where a long result is cut.
        **({"laptop": laptop} if laptop else {}),
        "chat_output": "$ %s\n%s" % (command, error),
        "command": command,
        "return_code": 1,
        "provider": PROVIDER,
    })


def _ran_on(install) -> Dict[str, Any]:
    """The laptop a command was sent to and whose login it ran with.

    Kept in the result, which is what an investigation stores for each step
    and what the chat shows on the command's card: a command run through a
    laptop acts as one person, and which one must be on record.
    """
    from services.laptop import store

    owner = store.owner_names([install.user_id]).get(install.user_id, "")
    return {
        "id": install.id,
        "name": install.name or "laptop",
        "owner_id": install.user_id,
        "owner": owner,
        "shared": bool(install.shared),
    }


def _whose(user_id: str) -> str:
    """Whose laptops this call may use. A run of Aurora's that a person is behind runs under an admin's
    account: the admin's own laptop is not that person's to use, so it is theirs and the shared ones. In a
    run nobody is behind, such as one of a monitor Aurora made, this is "", which owns none: the shared ones only."""
    from utils.auth.connector_access import role_account

    return role_account(user_id)


def _org_of(user_id: str) -> Optional[str]:
    from utils.auth.stateless_auth import resolve_org_id
    try:
        return resolve_org_id(user_id)
    except Exception:
        logger.debug("laptop tool: could not resolve the org of a user", exc_info=True)
        return None


def is_laptop_connected(user_id: str) -> bool:
    """Whether this person has a laptop that can run something for Aurora: their
    own, or one a colleague shares with the org.

    True while the laptop is closed too: the agent keeps its laptop tools and
    is told the laptop is offline when it calls one, instead of losing the
    tools between two turns.
    """
    if not user_id:
        return False
    try:
        from services.laptop import runner_enabled
        from services.laptop.routing import has_usable_install, usable_installs

        if not runner_enabled():
            return False
        org_id = _org_of(user_id)
        return bool(org_id) and has_usable_install(usable_installs(_whose(user_id), org_id))
    except Exception:
        logger.debug("laptop connection check failed for user %s", user_id)
        return False


def _describe(install, live: set) -> Dict[str, Any]:
    from services.laptop import apirules
    from services.laptop.routing import runnable_tools, scoped_accounts

    inventory = install.inventory if isinstance(install.inventory, dict) else {}
    runnable = runnable_tools(inventory)
    # Tools the laptop reads through their own API, each with the only requests
    # it makes. The list of requests is Aurora's own, not what the laptop says.
    apis = [
        {
            "tool": account["name"],
            "label": account.get("label") or account["name"],
            "host": account.get("host"),
            **({"settings": account["settings"]} if isinstance(account.get("settings"), dict) and account["settings"] else {}),
            "requests": apirules.requests_of(account["name"]),
        }
        for account in scoped_accounts(runnable.get(apirules.PROGRAM) or {})
        if isinstance(account.get("name"), str) and account["name"] in apirules.APIS
    ]
    programs = []
    for program, tool in sorted(runnable.items()):
        if program == apirules.PROGRAM:
            continue
        programs.append({
            "program": program,
            "version": tool.get("version"),
            "signed_in": tool.get("signed_in"),
            # The names to pass to --profile / --context, or to write as the host in --repo.
            "in_scope": [
                {k: v for k, v in account.items() if k != "in_scope" and v not in (None, "")}
                for account in scoped_accounts(tool)
            ],
            # For gh: the repository owners it may read ('all' when unlimited).
            # For gcloud: the projects it may read.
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
    } - set(runnable) - {api["tool"] for api in apis})
    return {
        "name": install.name or "laptop",
        "online": install.id in live,
        "last_seen": install.last_seen_at.isoformat() if install.last_seen_at else None,
        "programs": programs,
        "apis": apis,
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
        from services.laptop.routing import usable
        from services.laptop.store import org_installs

        org_id = _org_of(user_id)
        connected = org_installs(user_id, org_id) if org_id else []
        installs = usable(connected, _whose(user_id))
        if not installs:
            return json.dumps({"laptops": [], "message": (
                "No laptop is connected." if not connected else
                "No laptop you can use is connected: the %d in this organization belong to other "
                "people and are not shared. A laptop runs commands for its owner only, unless "
                "the owner shares it on the Laptops page." % len(connected))})
        live = channel.live_ids(install.id for install in installs)
        return json.dumps({
            "laptops": [_describe(install, live) for install in installs],
            "how_to_use": (
                "Run a program from 'programs' with laptop_exec, writing the whole command. "
                "When a program lists more than one name under 'in_scope', say which one with "
                "--profile (aws), --context (kubectl), --project=ID (gcloud) or --subscription NAME "
                "(az); for a GitHub server other than github.com write --repo HOST/ORG/REPO. "
                "gcloud takes the command first, then every flag as --name=value. "
                "A tool under 'apis' has no program: the laptop asks the tool's own API with the "
                "login it has there. Write one of the tool's 'requests' as "
                "laptop_exec(command=\"api TOOL METHOD PATH\"), adding --data '<JSON>' for a "
                "search, with the query string in the path. Only the requests listed are made. "
                "Only read-only commands run. "
                "'found_but_not_run' and 'also_configured' are tools the engineer has that "
                "Aurora does not run yet: mention them when they would have helped."
            ),
        })
    except Exception as exc:
        logger.exception("Error listing laptop tools")
        return json.dumps({"error": "Failed to list laptop tools: %s" % type(exc).__name__})


def _shape(command: str, result: Dict[str, Any], laptop: Optional[Dict[str, Any]] = None) -> str:
    refused = result.get("refused")
    if refused:
        return _refusal(command, "the laptop refused this command: %s" % refused, "LAPTOP_REFUSED",
                        laptop)
    stdout = (result.get("stdout") or "").strip()
    stderr = (result.get("stderr") or "").strip()
    exit_code = result.get("exit_code")
    if result.get("timed_out"):
        return _refusal(command, "the command timed out on the laptop", "LAPTOP_TIMEOUT", laptop)
    success = exit_code == 0
    response: Dict[str, Any] = {
        "success": success,
        "command": command,
        "final_command": command,
        "return_code": exit_code if isinstance(exit_code, int) else 1,
        "provider": PROVIDER,
        **({"laptop": laptop} if laptop else {}),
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
    gate = gate_command(user_id=user_id, tool_name="laptop_exec", command=command, shell=False)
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
    route = routing.pick(_whose(user_id), org_id, argv)
    if route.install is None:
        return _refusal(command, route.reason, route.code)

    from services.laptop import channel
    laptop = _ran_on(route.install)
    try:
        result = channel.dispatch(route.install.id, argv, timeout or DEFAULT_TIMEOUT_SECONDS)
    except channel.LaptopBusy as exc:
        # Nothing was sent. The same command can go out again in a moment.
        return _refusal(command, "%s. Nothing was sent: run this command again in a few seconds" % exc,
                        routing.BUSY)
    except channel.LaptopTimeout as exc:
        # It was handed over, so it may have run.
        return _refusal(command, str(exc), "LAPTOP_TIMEOUT", laptop)
    except channel.LaptopUnavailable as exc:
        return _refusal(command, str(exc), routing.OFFLINE)
    except Exception as exc:
        logger.exception("laptop_exec failed to reach a laptop")
        return _refusal(command, "Internal error: %s" % type(exc).__name__, "INTERNAL")
    logger.info("laptop_exec: a command for user %s ran on laptop %s of user %s (session %s)",
                user_id, laptop["id"], laptop["owner_id"], session_id or "-")
    return _shape(command, result, laptop)
