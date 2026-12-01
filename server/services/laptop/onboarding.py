"""What happens when a laptop first says what it has.

A laptop with something Aurora can run is, for this org, what a newly
connected cloud account is for another: Aurora maps what it reaches, then
looks for what nothing watches and writes checks for it. Both already exist
(prediscovery, then the Monitoring Coverage Scan); this only starts them.
"""

import logging
from typing import Any, Dict, Set, Tuple

from services.laptop.routing import runnable_tools, scoped_accounts
from services.laptop.store import Install
from utils.cache.redis_client import get_redis_client

logger = logging.getLogger(__name__)

# Long enough for the laptop's first poll to land, short enough that the
# engineer is still at the machine when the mapping starts.
_START_DELAY_SECONDS = 15
_DEBOUNCE_SECONDS = 600


def reach(inventory: Dict[str, Any]) -> Set[Tuple[str, str]]:
    """What a laptop can read, as {(program, profile-or-cluster)}."""
    pairs: Set[Tuple[str, str]] = set()
    for program, tool in runnable_tools(inventory).items():
        accounts = scoped_accounts(tool)
        if not accounts:
            pairs.add((program, ""))
        for account in accounts:
            pairs.add((program, str(account.get("name") or "")))
    return pairs


def start_mapping(user_id: str, org_id: str) -> bool:
    """Schedule prediscovery for this org, once per debounce window. Never raises."""
    try:
        client = get_redis_client()
        # Same key the connector path uses, so a laptop and a connector added
        # in the same few minutes start one mapping, not two.
        if client is None or not client.set(
            "prediscovery_pending:%s" % user_id, "1", nx=True, ex=_DEBOUNCE_SECONDS,
        ):
            return False
        from chat.background.prediscovery_task import run_prediscovery
        run_prediscovery.apply_async(
            kwargs={"user_id": user_id, "trigger": "new_connector"},
            countdown=_START_DELAY_SECONDS,
        )
        logger.info("[Laptop] scheduled mapping for org %s", org_id)
        return True
    except Exception:
        logger.warning("[Laptop] could not schedule mapping for org %s", org_id, exc_info=True)
        return False


def after_inventory(install: Install, previous: Dict[str, Any], current: Dict[str, Any]) -> bool:
    """Start mapping when this laptop can reach something it could not before."""
    if not reach(current) - reach(previous):
        return False
    return start_mapping(install.user_id, install.org_id)
