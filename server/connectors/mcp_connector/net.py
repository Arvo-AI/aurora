"""Destination validation shared by MCP transport, discovery, OAuth and refresh."""
import os
from utils.web.outbound import checked_address, origin


def allow_private_targets() -> bool:
    """Whether private/internal addresses are valid MCP targets.

    Defaults true so self-hosted installs (Compose or Helm) can register MCP servers
    on private cluster addresses without extra config, as before. A multi-tenant
    deployment must set MCP_ALLOW_PRIVATE_TARGETS=false so a tenant cannot aim Aurora
    at internal services. Loopback and link-local addresses are refused either way.
    """
    return os.getenv("MCP_ALLOW_PRIVATE_TARGETS", "true").strip().lower() == "true"


def assert_allowed_target(url: str) -> None:
    _, host, port = origin(url)
    allowed = allow_private_targets()
    checked_address(host, port, private=allowed, shared=allowed)
