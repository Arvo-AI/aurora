"""A Slack guest's memory extraction follows the viewer switch, not the admin session,
and personal memory is extracted only for a person's own chat."""

from utils.auth.connector_access import Access, pinned_roles
from services.memory.collector import _extract_memories


def _guest(monkeypatch, *, viewers_may_edit: bool):
    monkeypatch.setattr("services.memory.collector.get_org_id_for_user", lambda _uid: "org")
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda *_a, **_k: ["admin"])
    # The stored viewer switch; the editor switch keeps its default.
    monkeypatch.setattr(
        "utils.auth.viewer_run._org_flag_state",
        lambda _org, key, default=False: viewers_may_edit if key == "viewer_can_edit_memory" else default,
    )
    monkeypatch.setattr(
        "utils.auth.connector_access.general_viewer_access",
        lambda _uid: Access([], ["viewer"]),
    )


def test_a_slack_guest_does_not_extract_as_the_admin(monkeypatch):
    _guest(monkeypatch, viewers_may_edit=False)
    ran = {}
    monkeypatch.setattr(
        "services.memory.collector._run_extraction_agent",
        lambda *a, **k: ran.setdefault("ran", True),
    )
    result = _extract_memories("session-1", "admin-uid", access_as="general_viewer")
    assert result == {"status": "skipped", "reason": "memory_edits_disabled"}
    assert "ran" not in ran
    assert pinned_roles() is None


def test_a_slack_guest_extracts_when_viewers_may_edit(monkeypatch):
    _guest(monkeypatch, viewers_may_edit=True)
    seen = {}

    def _run(*_a, **_k):
        # The pin has to still be the viewer while the agent runs.
        seen["roles"] = pinned_roles()

    monkeypatch.setattr("services.memory.collector._run_extraction_agent", _run)
    monkeypatch.setattr(
        "services.memory.collector.get_hook",
        lambda _name: (lambda *_a, **_k: (True, "")),
    )
    monkeypatch.setattr(
        "services.memory.collector.LLMContextManager.load_context_history",
        lambda *_a, **_k: [{"role": "user", "content": "we ship Friday"}],
    )
    monkeypatch.setattr("services.memory.collector.build_memory_index", lambda *_a, **_k: "")
    result = _extract_memories("session-1", "admin-uid", access_as="general_viewer")
    assert result["status"] == "ok"
    assert seen["roles"] == ["viewer"]
    assert pinned_roles() is None


def _viewer_chat(monkeypatch):
    """A viewer who may not modify org memory, with the extraction agent recorded."""
    monkeypatch.setattr("services.memory.collector.get_org_id_for_user", lambda _uid: "org")
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda *_a, **_k: ["viewer"])
    monkeypatch.setattr("utils.auth.viewer_run._org_flag_state", lambda _org, _key, default=False: False)
    monkeypatch.setattr("services.memory.collector.get_hook", lambda _name: (lambda *_a, **_k: (True, "")))
    monkeypatch.setattr(
        "services.memory.collector.LLMContextManager.load_context_history",
        lambda *_a, **_k: [{"role": "user", "content": "I prefer short answers"}],
    )
    monkeypatch.setattr("services.memory.collector.build_memory_index", lambda *_a, **_k: "")
    monkeypatch.setattr("services.memory.personal.tool_entries", lambda _uid: [{"title": "Style"}])
    seen = {}

    def _run(_messages, memory_index, user_id, *_a, **_k):
        from services.memory.personal import personal_owner

        seen["index"] = memory_index
        seen["owner"] = personal_owner(user_id)

    monkeypatch.setattr("services.memory.collector._run_extraction_agent", _run)
    return seen


def test_a_viewers_own_chat_extracts_into_personal_memory_only(monkeypatch):
    seen = _viewer_chat(monkeypatch)
    result = _extract_memories("session-1", "viewer-uid", personal=True)
    assert result["status"] == "ok"
    assert seen["owner"] == "viewer-uid"
    assert "- personal/Style" in seen["index"]
    assert "This person may not modify org memory" in seen["index"]


def test_a_viewers_background_turn_is_not_extracted(monkeypatch):
    seen = _viewer_chat(monkeypatch)
    # No personal memory for the turn, and org memory is refused: nothing to do.
    result = _extract_memories("session-1", "viewer-uid")
    assert result == {"status": "skipped", "reason": "memory_edits_disabled"}
    assert seen == {}


def test_a_slack_guest_gets_no_personal_memory_even_when_asked_for(monkeypatch):
    _guest(monkeypatch, viewers_may_edit=False)
    result = _extract_memories("session-1", "admin-uid", access_as="general_viewer", personal=True)
    assert result == {"status": "skipped", "reason": "memory_edits_disabled"}


def test_an_editors_background_turn_keeps_personal_memory_off(monkeypatch):
    seen = _viewer_chat(monkeypatch)
    monkeypatch.setattr("utils.auth.enforcer.get_user_roles_in_org", lambda *_a, **_k: ["admin"])
    result = _extract_memories("session-1", "admin-uid")
    assert result["status"] == "ok"
    assert seen["owner"] is None
    assert "personal" not in seen["index"]
