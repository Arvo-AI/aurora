"""Which laptop runs a command.

A laptop acts with its owner's own logins, so it runs commands for its owner
and for nobody else, unless the owner shares it with the org. Of the laptops a
person may use, a command goes to one that is connected right now, says it has
the program, and has the profile or cluster the command names in scope. What a
laptop says about itself only picks the laptop; the laptop still decides for
itself whether to run the command.
"""

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from services.laptop import apirules, channel, cloudrules, runner_enabled
from services.laptop.readonly import _flag_values
from services.laptop.store import Install, org_installs

logger = logging.getLogger(__name__)

OFFLINE = "LAPTOP_OFFLINE"
BUSY = "LAPTOP_BUSY"
NOT_CONNECTED = "LAPTOP_NOT_CONNECTED"
NOT_SHARED = "LAPTOP_NOT_SHARED"
TOOL_MISSING = "LAPTOP_TOOL_MISSING"
OUT_OF_SCOPE = "LAPTOP_OUT_OF_SCOPE"

# The flag that names which login a command uses, per program, and the kind of
# account entry the laptop reports for it.
_SCOPE_FLAGS = {
    "aws": ("--profile", "profile"),
    "kubectl": ("--context", "context"),
    "gh": ("--hostname", "host"),
    "az": ("--subscription", "subscription"),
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
    if argv[0] == apirules.PROGRAM:
        # `api NAME ...`: the tool is the login.
        return argv[1] if len(argv) > 1 else None
    if argv[0] == "gcloud":
        return cloudrules.gcloud_project(argv[1:])
    spec = _SCOPE_FLAGS.get(argv[0])
    if not spec:
        return None
    # A command that names one twice never gets here: readonly.rejection refuses it.
    named = _flag_values(argv[1:], [spec[0]])
    if named:
        return named[0]
    if argv[0] == "gh":
        # Everything but `gh api` names another server inside the repository.
        for repo in _flag_values(argv[1:], ["--repo", "-R"]):
            parts = repo.split("/")
            if len(parts) == 3:
                return parts[0].lower()
    return None


def scope_names(program: str, tool: Dict[str, Any]) -> List[str]:
    """What a command may name to pick a login of *tool*: profiles, contexts, hosts,
    subscriptions, the tools read through their API, or (gcloud) projects."""
    if program == "gcloud":
        limits = tool.get("scope")
        projects = limits.get("projects") if isinstance(limits, dict) else None
        return [str(p) for p in projects] if isinstance(projects, list) else []
    return [str(account.get("name")) for account in scoped_accounts(tool)]


def _serves(install: Install, program: str, named: Optional[str]) -> bool:
    tool = runnable_tools(install.inventory).get(program)
    if tool is None:
        return False
    if named is None:
        return True
    if named in scope_names(program, tool):
        return True
    # A subscription is also named by its id.
    return program == "az" and any(
        str(account.get("id") or "").lower() == named.lower() for account in scoped_accounts(tool))


def has_usable_install(installs: List[Install]) -> bool:
    return any(runnable_tools(install.inventory) for install in installs)


def usable(installs: List[Install], user_id: str) -> List[Install]:
    """The laptops *user_id* may run commands on: their own, and the ones shared with the org."""
    return [i for i in installs if i.user_id == user_id or i.shared]


def usable_installs(user_id: str, org_id: str) -> List[Install]:
    return usable(org_installs(user_id, org_id), user_id)


def any_online(user_id: str, org_id: str) -> bool:
    """Whether a laptop *user_id* may use could take a command right now."""
    if not runner_enabled():
        return False
    installs = [i for i in usable_installs(user_id, org_id) if runnable_tools(i.inventory)]
    return bool(channel.live_ids(i.id for i in installs))


def reach(user_id: str, org_id: str) -> Optional[List[str]]:
    """Whose work can run on a laptop of *org_id* right now.

    None when anyone's can (a shared laptop is open). Otherwise the ids of the
    people whose own laptop is open: empty when none is. *user_id* is only the
    member the org is read as.
    """
    if not runner_enabled():
        return []
    installs = [i for i in org_installs(user_id, org_id) if runnable_tools(i.inventory)]
    live = channel.live_ids(i.id for i in installs)
    online = [i for i in installs if i.id in live]
    if any(i.shared for i in online):
        return None
    return sorted({i.user_id for i in online})


def pick(user_id: str, org_id: str, argv: List[str]) -> Route:
    """The laptop that should run *argv*, or why none can."""
    if not runner_enabled():
        return Route(code=NOT_CONNECTED, reason="the laptop runner is turned off on this install")
    connected = org_installs(user_id, org_id)
    if not connected:
        return Route(code=NOT_CONNECTED, reason="no laptop is connected to this organization")
    installs = usable(connected, user_id)
    if not installs:
        return Route(code=NOT_SHARED, reason=(
            "the laptops connected to this organization belong to other people and none is "
            "shared with it. A laptop runs commands for its owner only, unless the owner "
            "shares it on the Laptops page in Aurora"))
    program = argv[0]
    with_program = [i for i in installs if _serves(i, program, None)]
    if not with_program:
        return Route(code=TOOL_MISSING, reason=(
            "no connected laptop has a login for a tool read through its API"
            if program == apirules.PROGRAM else
            "no connected laptop has '%s' set up for Aurora" % program))
    named = _named_scope(argv)
    candidates = [i for i in with_program if _serves(i, program, named)]
    if not candidates:
        in_scope = sorted({
            name
            for i in with_program
            for name in scope_names(program, runnable_tools(i.inventory)[program])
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
    # The asker's own laptop first, then a shared one, whichever was heard from last.
    online.sort(key=lambda i: (i.user_id != user_id, -(i.last_seen_at.timestamp() if i.last_seen_at else 0)))
    return Route(install=online[0])
