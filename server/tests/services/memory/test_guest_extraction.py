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
    monkeypatch.setattr("services.memory.personal.own_private_chat", lambda _uid, session: session == "session-1")
    seen = {}

    def _run(_messages, memory_index, user_id, *_a, **_k):
        from services.memory.personal import personal_owner

        seen["index"] = memory_index
        seen["personal"] = _a[2]
        seen["owner"] = personal_owner(user_id)

    monkeypatch.setattr("services.memory.collector._run_extraction_agent", _run)
    return seen


def test_a_viewers_own_chat_extracts_into_personal_memory_only(monkeypatch):
    seen = _viewer_chat(monkeypatch)
    result = _extract_memories("session-1", "viewer-uid", personal=True)
    assert result["status"] == "ok"
    assert seen["owner"] == "viewer-uid"
    assert seen["personal"] is True
    assert "- personal/Style" in seen["index"]
    assert "This person may not modify org memory" in seen["index"]


def test_a_turn_in_an_incident_chat_is_not_extracted_into_personal_memory(monkeypatch):
    seen = _viewer_chat(monkeypatch)
    # The chat is looked up again here: "incident-chat" is not the viewer's own.
    result = _extract_memories("incident-chat", "viewer-uid", personal=True)
    assert result == {"status": "skipped", "reason": "memory_edits_disabled"}
    assert seen == {}


def test_a_reused_worker_does_not_answer_from_its_last_run(monkeypatch):
    from types import SimpleNamespace

    from utils.cloud import cloud_utils

    seen = _viewer_chat(monkeypatch)
    # The thread ran a background RCA before this task and still holds its state.
    monkeypatch.setattr(cloud_utils._context, "state", SimpleNamespace(is_background=True), raising=False)
    monkeypatch.setattr(cloud_utils._context, "session_id", "incident-chat", raising=False)
    result = _extract_memories("session-1", "viewer-uid", personal=True)
    assert result["status"] == "ok"
    assert seen["owner"] == "viewer-uid"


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
    assert seen["personal"] is False
    assert "personal" not in seen["index"]


def test_the_extractor_reads_the_newest_turn_apart_from_the_earlier_ones():
    """A note the person deleted must not be saved again from the turn that
    asked for it, so the prompt can tell that turn from the newest one."""
    from langchain_core.messages import AIMessage, HumanMessage

    from services.memory.collector import _PERSONAL_NOTE, _conversation_text

    text = _conversation_text([
        HumanMessage(content="Remember that I am on leave until May"),
        AIMessage(content="Saved."),
        {"role": "user", "content": "How many pods run in payments?"},
        AIMessage(content="Three."),
    ])
    earlier, newest = text.split("THE NEWEST TURN:")
    assert earlier.startswith("EARLIER TURNS:")
    assert "on leave until May" in earlier
    assert "on leave until May" not in newest
    assert "How many pods" in newest
    assert "Three." in newest
    assert "THE NEWEST TURN only" in _PERSONAL_NOTE

    # A first turn has nothing before it, and a long chat keeps its newest turn whole.
    assert _conversation_text([HumanMessage(content="I prefer short answers")]) == "User: I prefer short answers"
    long = _conversation_text([HumanMessage(content="a" * 500), HumanMessage(content="b" * 50)], max_chars=100)
    assert "b" * 50 in long
    assert "a" * 60 not in long

    # A turn of many tool calls still starts with what the person wrote.
    busy = _conversation_text(
        [HumanMessage(content="I am on the payments team. Why is checkout slow?")]
        + [AIMessage(content=f"step {i} " + "x" * 90) for i in range(50)],
        max_chars=1000,
    )
    assert busy.startswith("User: I am on the payments team")
    assert "step 49" in busy
    assert "step 0 " not in busy
    assert len(busy) <= 1000

    # A pasted log with the question after it: the start, the question and the answer all stay.
    pasted = _conversation_text(
        [HumanMessage(content="Here is the log. " + "x" * 5000 + " Why did it fail? I am on call this week."),
         AIMessage(content="y" * 3000 + " The disk was full.")],
        max_chars=1000,
    )
    assert pasted.startswith("User: Here is the log.")
    assert "I am on call this week." in pasted
    assert "The disk was full." in pasted
    assert len(pasted) <= 1000
    # With a short answer the message takes the room the answer leaves.
    roomy = _conversation_text([HumanMessage(content="q" * 700), AIMessage(content="Done.")], max_chars=1000)
    assert "q" * 700 in roomy
    assert roomy.endswith("Done.")
    alone = _conversation_text([HumanMessage(content="z" * 3000 + " the end")], max_chars=1000)
    assert alone.startswith("User: zzz")
    assert alone.endswith("the end")
    assert len(alone) <= 1000


def test_the_newest_turn_fits_its_limit_and_keeps_both_ends_whatever_the_sizes():
    import random

    from langchain_core.messages import AIMessage, HumanMessage

    from services.memory.collector import _conversation_text

    rng = random.Random(7)
    for _ in range(500):
        limit = rng.randrange(120, 400)
        asked = "START " + "q" * rng.randrange(0, 600) + " ASKED"
        replies = [AIMessage(content="r" * rng.randrange(0, 300) + f" END{i}") for i in range(rng.randrange(0, 4))]
        turn = _conversation_text([HumanMessage(content=asked), *replies], max_chars=limit)
        assert len(turn) <= limit
        assert turn.startswith("User: START")
        assert "ASKED" in turn
        if replies:
            assert turn.endswith(f"END{len(replies) - 1}")


def test_a_run_with_no_personal_memory_is_read_as_before_from_its_end():
    """An investigation's first message is a long prompt nobody typed: it gets
    no share of the space, and the tool results and the report keep theirs."""
    from langchain_core.messages import AIMessage, HumanMessage

    from chat.backend.agent.utils.chat_context_manager import ChatContextManager
    from services.memory.collector import _conversation_text

    run = [HumanMessage(content="PROMPT " + "e" * 5000)] + [AIMessage(content=f"finding {i} " + "f" * 80) for i in range(20)]

    text = _conversation_text(run, max_chars=1000, personal=False)

    assert text == ChatContextManager._format_messages_for_summary(run)[-1000:]
    assert "PROMPT" not in text
    assert "NEWEST TURN" not in text
    assert "PROMPT" in _conversation_text(run, max_chars=1000)
