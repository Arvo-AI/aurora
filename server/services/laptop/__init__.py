"""Laptop runner: read-only commands run on an engineer's own machine.

An org with no connectors can still be checked and investigated. The `aurora`
CLI on a laptop asks this server for work, runs each command with the login the
engineer already has (aws, kubectl, gh, ...) and posts the output back. Aurora
holds no credential for that org, and nothing runs while no laptop is connected.

Two things here are trusted and one is not:

- The server decides what to ask for, and refuses anything that is not a read
  before it is sent (services/laptop/readonly.py).
- The CLI decides again, with its own list, and refuses what it does not know.
- What a laptop says about itself (its inventory) is used to route commands and
  to tell the agent what exists. It is never used to decide what is allowed.
"""

import os

# The provider a detection check carries when its command runs on a laptop.
PROVIDER_LAPTOP = "laptop"


def runner_enabled() -> bool:
    """The switch for the whole feature (LAPTOP_RUNNER_ENABLED=false turns it off)."""
    return (os.getenv("LAPTOP_RUNNER_ENABLED") or "true").strip().lower() != "false"


def anonymous_accounts_enabled() -> bool:
    """Whether the CLI may create an org with no sign-up, to be claimed later.

    Off unless the install turns it on: it is a public endpoint that creates
    accounts, which a hosted service wants and a private install usually does not.
    """
    return runner_enabled() and (
        (os.getenv("LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED") or "false").strip().lower() == "true"
    )


def unclaimed_ttl_hours() -> int:
    """How long an unclaimed org keeps working before it must be claimed."""
    try:
        hours = int(os.getenv("LAPTOP_UNCLAIMED_TTL_HOURS") or 72)
    except ValueError:
        hours = 72
    return max(1, min(hours, 24 * 30))
