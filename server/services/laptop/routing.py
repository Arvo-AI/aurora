"""Which laptop runs a command.

An org can have several laptops. A command goes to one that is connected right
now, says it has the program, and has the profile or cluster the command names
in scope. What a laptop says about itself only picks the laptop; the laptop
still decides for itself whether to run the command.
"""

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from services.laptop import channel, runner_enabled
from services.laptop.store import Install, org_installs

logger = logging.getLogger(__name__)

OFFLINE = "LAPTOP_OFFLINE"
NOT_CONNECTED = "LAPTOP_NOT_CONNECTED"
TOOL_MISSING = "LAPTOP_TOOL_MISSING"
OUT_OF_SCOPE = "LAPTOP_OUT_OF_SCOPE"

# The flag that names which login a command uses, per program, and the kind of
# account entry the laptop reports for it.
_SCOPE_FLAGS = {
    "aws": ("--profile", "profile"),
    "kubectl": ("--context", "context"),
    "gh": ("--hostname", "host"),
}


@dataclass(frozen=True)
class Route:
    install: Optional[Install] = None
    code: str = ""
    reason: str = ""


def runnable_tools(inventory: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """{program: tool entry} for the programs this laptop says it can run for Aurora."""
    tools = inventory.get("tools") if isinstance(inventory, dict) else None
    out: Dict[str, Dict[str, Any]] = {}
    for tool in tools if isinstance(tools, list) else []:
        if isinstance(tool, dict) and tool.get("runnable") and isinstance(tool.get("id"), str):
            out[tool["id"]] = tool
    return out


def scoped_accounts(tool: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The profiles, contexts or hosts of *tool* the laptop will act on."""
    accounts = tool.get("accounts")
    return [a for a in accounts if isinstance(a, dict) and a.get("in_scope")] \
        if isinstance(accounts, list) else []


def _named_scope(argv: List[str]) -> Optional[str]:
    """The profile, context or host *argv* names, or None when it names none."""
    spec = _SCOPE_FLAGS.get(argv[0])
    if not spec:
        return None
    flag = spec[0]
    for index, token in enumerate(argv[1:], start=1):
        if token == flag and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith(flag + "="):
            return token.split("=", 1)[1]
    return None


def _serves(install: Install, program: str, named: Optional[str]) -> bool:
    tool = runnable_tools(install.inventory).get(program)
    if tool is None:
        return False
    if named is None:
        return True
    return any(account.get("name") == named for account in scoped_accounts(tool))


def has_usable_install(installs: List[Install]) -> bool:
    return any(runnable_tools(install.inventory) for install in installs)


def any_online(user_id: str, org_id: str) -> bool:
    """Whether a laptop of this org could take a command right now."""
    if not runner_enabled():
        return False
    installs = [i for i in org_installs(user_id, org_id) if runnable_tools(i.inventory)]
    return bool(channel.live_ids(i.id for i in installs))


def pick(user_id: str, org_id: str, argv: List[str]) -> Route:
    """The laptop that should run *argv*, or why none can."""
    if not runner_enabled():
        return Route(code=NOT_CONNECTED, reason="the laptop runner is turned off on this install")
    installs = org_installs(user_id, org_id)
    if not installs:
        return Route(code=NOT_CONNECTED, reason="no laptop is connected to this organization")
    program = argv[0]
    with_program = [i for i in installs if _serves(i, program, None)]
    if not with_program:
        return Route(code=TOOL_MISSING,
                     reason="no connected laptop has '%s' set up for Aurora" % program)
    named = _named_scope(argv)
    candidates = [i for i in with_program if _serves(i, program, named)]
    if not candidates:
        in_scope = sorted({
            str(account.get("name"))
            for i in with_program
            for account in scoped_accounts(runnable_tools(i.inventory)[program])
        })
        return Route(code=OUT_OF_SCOPE, reason=(
            "'%s' is not in scope on any connected laptop (in scope: %s)"
            % (named, ", ".join(in_scope) or "none")))
    live = channel.live_ids(i.id for i in candidates)
    online = [i for i in candidates if i.id in live]
    if not online:
        return Route(code=OFFLINE, reason=(
            "no laptop is online right now. Laptop commands run only while an engineer "
            "has their coding agent open"))
    # The owner's own laptop first, then whichever was heard from last.
    online.sort(key=lambda i: (i.user_id != user_id, -(i.last_seen_at.timestamp() if i.last_seen_at else 0)))
    return Route(install=online[0])
