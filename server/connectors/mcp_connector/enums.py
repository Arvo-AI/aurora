"""Closed sets of strings the per-user and custom MCP code compares against.

Each member equals its stored or wire value, so a ``StrEnum`` can be read from the
database, sent in a form, and compared with a plain string without conversion.
"""

from __future__ import annotations

from enum import StrEnum


class LinkStatus(StrEnum):
    NOT_LINKED = "not_linked"
    LINKED = "linked"
    RECONNECT = "reconnect"
    UNAVAILABLE = "unavailable"


class GrantType(StrEnum):
    REFRESH_TOKEN = "refresh_token"
    CLIENT_CREDENTIALS = "client_credentials"
