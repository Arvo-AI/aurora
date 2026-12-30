"""A chat connection ends once its user is removed (utils.auth.internal_service.close_when_removed)."""

import asyncio

import pytest

from utils.auth import internal_service
from utils.auth.internal_service import close_when_removed

MEMBER = ("org-acme", "Acme", True, False, False)


class _Socket:
    def __init__(self):
        self.closed = None

    async def close(self, code, reason):
        self.closed = (code, reason)


def _watch(answers):
    """Run the watch against one lookup answer per tick; returns the socket and the ticks used."""
    socket, seen = _Socket(), []

    def lookup(user_id):
        seen.append(user_id)
        answer = answers[len(seen) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def run():
        await asyncio.wait_for(close_when_removed(socket, "u-1", "org-acme", interval=0, lookup=lookup), 5)

    asyncio.run(run())
    return socket, len(seen)


def test_a_removed_user_is_disconnected():
    socket, ticks = _watch([MEMBER, MEMBER, None])
    assert socket.closed == (1008, "Account removed")
    assert ticks == 3


def test_a_user_moved_to_another_org_is_disconnected_without_being_signed_out():
    # The browser signs out on "Account removed" only; on this it reconnects into the new organization.
    socket, _ = _watch([("org-other", "Other", True, False, False)])
    assert socket.closed == (1008, "Organization changed")


def test_a_failed_lookup_is_not_taken_for_a_removal():
    socket, ticks = _watch([RuntimeError("database away"), MEMBER, None])
    assert socket.closed == (1008, "Account removed")
    assert ticks == 3


@pytest.mark.parametrize("member, reason", [
    (None, "Account removed"),                                   # the account is gone
    # Moved to another organization: the account exists, so the browser is not signed out.
    (("org-2", "Other", True, False, False), "Organization changed"),
    (("org-1", "Team", False, False, False), "Account setup required"),  # email not verified yet
    (("org-1", "Team", True, False, False), None),
])
def test_the_chat_is_told_apart_a_removed_account_from_an_unfinished_one(monkeypatch, member, reason):
    """Noticed on a message or a reconnect, a removal gets the reason the browser signs out on."""
    monkeypatch.setattr(internal_service, "lookup_user_membership", lambda _user: member)
    assert internal_service.account_refusal("u-1", "org-1") == reason
    assert internal_service.account_ready("u-1", "org-1") is (reason is None)


def test_a_lookup_that_fails_is_not_a_removal(monkeypatch):
    def fail(_user):
        raise RuntimeError("database down")

    monkeypatch.setattr(internal_service, "lookup_user_membership", fail)
    assert internal_service.account_refusal("u-1", "org-1") == "Account setup required"


def test_what_the_account_was_running_is_stopped_before_the_connection_closes():
    socket, order = _Socket(), []
    real_close = socket.close

    async def close(code, reason):
        order.append("closed")
        await real_close(code, reason)

    socket.close = close
    asyncio.run(asyncio.wait_for(
        close_when_removed(socket, "u-1", "org-acme", interval=0, lookup=lambda _user: None,
                           on_gone=lambda: order.append("runs stopped")), 5))
    assert order == ["runs stopped", "closed"]
