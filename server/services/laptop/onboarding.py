"""What happens when a laptop first says what it has.

A laptop with something Aurora can run is, for this org, what a newly
connected cloud account is for another: Aurora maps what it reaches, then
looks for what nothing watches and writes checks for it. Both already exist
(prediscovery, then the Monitoring Coverage Scan); this only starts them.

Setup reports the inventory before any coding-agent session has connected the
laptop, and a mapping started then reads nothing. So a mapping is asked for
here and starts once a laptop of the org is connected: at once if one already
is, otherwise with the first poll of the next one.
"""

import logging
from typing import Any, Dict, Set, Tuple

from services.laptop import routing
from services.laptop.routing import runnable_tools, scoped_accounts
from services.laptop.store import Install
from utils.cache.redis_client import get_redis_client

logger = logging.getLogger(__name__)

# A mapping starts only once a laptop is connected, so this is just long
# enough for the inventory that asked for it to be saved.
_START_DELAY_SECONDS = 5
_DEBOUNCE_SECONDS = 600
# How long a mapping that was asked for waits for a laptop to connect.
_WANTED_SECONDS = 30 * 24 * 3600


def _wanted(org_id: str) -> str:
    return "laptop:map_wanted:%s" % org_id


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


def _start_wanted(user_id: str, org_id: str) -> bool:
    """Start the mapping this org is waiting for, if it is. Never raises."""
    try:
        client = get_redis_client()
        if client is None or not client.exists(_wanted(org_id)):
            return False
        # Debounced means another mapping started minutes ago. The note stays,
        # and the next laptop to connect tries again.
        if not start_mapping(user_id, org_id):
            return False
        client.delete(_wanted(org_id))
        return True
    except Exception:
        logger.warning("[Laptop] could not start the mapping org %s is waiting for", org_id,
                       exc_info=True)
        return False


def want_mapping(user_id: str, org_id: str) -> bool:
    """Ask for this org to be mapped. True when the mapping started now.

    With no laptop connected it only leaves a note, and `on_connected` starts
    the mapping when one connects. Never raises.
    """
    try:
        client = get_redis_client()
        if client is None:
            return False
        client.set(_wanted(org_id), "1", ex=_WANTED_SECONDS)
        if not routing.any_online(user_id, org_id):
            return False
    except Exception:
        logger.warning("[Laptop] could not ask for a mapping of org %s", org_id, exc_info=True)
        return False
    return _start_wanted(user_id, org_id)


def on_connected(install: Install) -> bool:
    """A laptop's first poll after being away. Starts the mapping its org is waiting for."""
    return _start_wanted(install.user_id, install.org_id)


def after_inventory(install: Install, previous: Dict[str, Any], current: Dict[str, Any]) -> bool:
    """Ask for a mapping when this laptop can reach something it could not before."""
    if not reach(current) - reach(previous):
        return False
    return want_mapping(install.user_id, install.org_id)
