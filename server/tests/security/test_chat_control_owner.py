import asyncio
from unittest.mock import Mock

from utils.cloud import infrastructure_confirmation as confirmations


def test_reply_belongs_to_the_authenticated_actor_and_open_prompt(monkeypatch):
    record = {"session_id": "session-a", "user_id": "actor-a", "result": None, "options": {"cancel"}}
    monkeypatch.setattr(confirmations, "_pending_confirmations", {"prompt-a": record})
    cleared = Mock()
    monkeypatch.setattr(confirmations, "_clear_pending_turn", cleared)
    bind = Mock()
    data = {"confirmation_id": "prompt-a", "decision": "cancel", "session_id": "session-a"}
    def resolve(actor, session):
        return asyncio.run(confirmations.handle_websocket_confirmation_response(
            data, user_id=actor, session_id=session, bind_sender=bind))
    assert not resolve("actor-b", "session-a")
    assert not resolve("actor-a", "session-b")
    bind.assert_not_called()
    assert resolve("actor-a", "session-a")
    assert not resolve("actor-a", "session-a")
    bind.assert_called_once()
    cleared.assert_called_once()
    assert record["result"] == "cancel"


def test_cancel_selects_both_owner_and_session(monkeypatch):
    records = {key: {"user_id": user, "session_id": session, "result": None}
               for key, user, session in [("a", "actor-a", "session-a"), ("b", "actor-b", "session-a"),
                                          ("c", "actor-a", "session-b")]}
    monkeypatch.setattr(confirmations, "_pending_confirmations", records)
    assert confirmations.cancel_pending_confirmations_for_session("session-a", user_id="actor-a") == 1
    assert [r["result"] for r in records.values()] == ["cancel", None, None]
