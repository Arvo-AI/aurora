"""Destination validation shared by MCP transport, discovery, OAuth and refresh."""
import os
from utils.web.outbound import checked_address, origin


def allow_private_targets() -> bool:
    return os.getenv("MCP_ALLOW_PRIVATE_TARGETS", "false").strip().lower() == "true"


def assert_allowed_target(url: str) -> None:
    _, host, port = origin(url)
    checked_address(host, port, private=allow_private_targets())
