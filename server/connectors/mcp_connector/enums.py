"""Closed sets of strings the per-user and custom MCP code compares against.

Each member equals its wire value, so a ``StrEnum`` can be sent in a form and compared
with a plain string without conversion.
"""

from __future__ import annotations

from enum import StrEnum


class GrantType(StrEnum):
    CLIENT_CREDENTIALS = "client_credentials"
