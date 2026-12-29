"""Personal memory: one person's notes, kept apart from everyone else's.

Three things are checked: who gets personal memory at all (``personal_owner``),
that every statement on ``user_memories`` is filtered on the owner, and that the
agent's memory tools reach one person's entries only, without asking the Access
tab's org-memory switches.
"""

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.memory import personal
from utils.auth.connector_access import Access, aurora_access, pin_sender_access
from utils.auth.connector_access import pop_connector_access, push_connector_access

ORG = "org-1"


class _Store:
    """Stands in for the user_memories table: rows keyed by (org, owner)."""

    def __init__(self):
        self.rows = {}
        self.next_id = 0

    def _mine(self, org, owner):
        return self.rows.setdefault((org, owner), {})

    def list_entries(self, _cursor, org, owner):
        return [dict(e) for e in self._mine(org, owner).values()]

    def get_entry(self, _cursor, org, owner, *, entry_id="", title="", lock=False):
        for entry in self._mine(org, owner).values():
            if entry["id"] == entry_id or (title and entry["title"] == title):
                return dict(entry)
        return None

    def create_entry(self, _cursor, org, owner, title, content, description="", *, edited_by):
        mine = self._mine(org, owner)
        if any(e["title"] == title for e in mine.values()):
            raise personal.PersonalMemoryError("conflict", "exists")
        self.next_id += 1
        entry = {
            "id": f"id-{self.next_id}", "title": title, "category": "personal",
            "description": description or None, "content": personal._clean_content(content),
            "last_edited_by": edited_by, "updated_at": None,
        }
        mine[entry["id"]] = entry
        return dict(entry)

    def update_entry(self, _cursor, org, owner, entry_id, *, edited_by, title=None,
                     description=None, content=None):
        entry = self._mine(org, owner).get(entry_id)
        if entry is None:
            return None
        for key, value in (("title", title), ("description", description), ("content", content)):
            if value is not None:
                entry[key] = value
        entry["last_edited_by"] = edited_by
        return dict(entry)

    def delete_entry(self, _cursor, org, owner, entry_id):
        return self._mine(org, owner).pop(entry_id, None) is not None


@pytest.fixture
def store(monkeypatch):
    """The personal module over an in-memory table, with no database."""
    fake = _Store()
    for name in ("list_entries", "get_entry", "create_entry", "update_entry", "delete_entry"):
        monkeypatch.setattr(personal, name, getattr(fake, name))
    pool = MagicMock()
    monkeypatch.setattr(personal, "db_pool", pool)
    monkeypatch.setattr(personal, "set_rls_context", lambda *_a, **_k: ORG)
    return fake


@contextmanager
def _background_run():
    from utils.cloud import cloud_utils

    token = cloud_utils._state_var.set(SimpleNamespace(is_background=True))
    try:
        yield
    finally:
        cloud_utils._state_var.reset(token)


@contextmanager
def _slack_guest(monkeypatch):
    monkeypatch.setattr(
        "utils.auth.connector_access.general_viewer_access", lambda _uid: Access([], ["viewer"])
    )
    with pin_sender_access("owner", "general_viewer"):
        yield


@contextmanager
def _aurora_run(monkeypatch):
    monkeypatch.setattr("utils.auth.connector_access.load_team_grants", lambda *_a: [])
    token = push_connector_access(aurora_access("owner"))
    try:
        yield
    finally:
        pop_connector_access(token)


# ---------------------------------------------------------------------------
# Who gets personal memory
# ---------------------------------------------------------------------------


def test_a_person_in_their_own_chat_owns_their_memory():
    assert personal.personal_owner("alice") == "alice"
    assert personal.personal_owner("") is None
    assert personal.personal_owner(None) is None


def test_a_slack_guest_never_gets_the_connector_owners_memory(monkeypatch):
    # The guest's run carries the id of whoever connected Slack.
    with _slack_guest(monkeypatch):
        assert personal.personal_owner("owner") is None
    assert personal.personal_owner("owner") == "owner"


def test_a_run_aurora_started_has_no_personal_memory(monkeypatch):
    with _aurora_run(monkeypatch):
        assert personal.personal_owner("owner") is None


def test_a_background_run_has_no_personal_memory():
    with _background_run():
        assert personal.personal_owner("alice") is None
    assert personal.personal_owner("alice") == "alice"


def test_a_task_can_turn_personal_memory_off():
    with personal.without_personal_memory():
        assert personal.personal_owner("alice") is None
    assert personal.personal_owner("alice") == "alice"


# ---------------------------------------------------------------------------
# Storage: every statement names the owner
# ---------------------------------------------------------------------------


def _recording_cursor():
    cursor = MagicMock()
    cursor.fetchone.return_value = (0,)
    cursor.fetchall.return_value = []
    cursor.rowcount = 0
    return cursor


def _statements(cursor):
    return [(call.args[0], call.args[1]) for call in cursor.execute.call_args_list]


def test_every_statement_on_the_table_is_filtered_on_the_owner():
    cursor = _recording_cursor()
    cursor.fetchone.return_value = None
    personal.list_entries(cursor, ORG, "alice")
    personal.get_entry(cursor, ORG, "alice", entry_id="e1")
    personal.get_entry(cursor, ORG, "alice", title="Notes", lock=True)
    personal.update_entry(cursor, ORG, "alice", "e1", edited_by="user", content="x")
    personal.delete_entry(cursor, ORG, "alice", "e1")

    statements = _statements(cursor)
    assert len(statements) == 5
    for sql, params in statements:
        assert "user_memories" in sql
        assert "org_id = %s AND user_id = %s" in sql
        assert ORG in params
        assert "alice" in params


def test_create_stores_the_owner_and_refuses_a_taken_title():
    cursor = _recording_cursor()
    # The count, then an INSERT that returned no row: the title exists.
    cursor.fetchone.side_effect = [(0,), None]
    with pytest.raises(personal.PersonalMemoryError) as refused:
        personal.create_entry(cursor, ORG, "alice", "Notes", "text", edited_by="user")
    assert refused.value.code == "conflict"
    insert_sql, insert_params = _statements(cursor)[-1]
    assert "ON CONFLICT (org_id, user_id, title) DO NOTHING" in insert_sql
    assert insert_params[:3] == (ORG, "alice", "Notes")


def test_create_refuses_past_the_entry_limit():
    cursor = _recording_cursor()
    cursor.fetchone.return_value = (personal.MAX_ENTRIES,)
    with pytest.raises(personal.PersonalMemoryError) as refused:
        personal.create_entry(cursor, ORG, "alice", "Notes", "text", edited_by="user")
    assert refused.value.code == "full"
    assert not any("INSERT" in sql for sql, _ in _statements(cursor))


@pytest.mark.parametrize("title, content, code", [
    ("", "text", "invalid"),
    ("t" * (personal.MAX_TITLE + 1), "text", "invalid"),
    ("Notes", "   ", "invalid"),
    pytest.param("Notes", "x" * (personal.MAX_CONTENT + 1), "too_large", id="content-too-large"),
])
def test_create_validates_before_it_touches_the_table(title, content, code):
    cursor = _recording_cursor()
    with pytest.raises(personal.PersonalMemoryError) as refused:
        personal.create_entry(cursor, ORG, "alice", title, content, edited_by="user")
    assert refused.value.code == code
    cursor.execute.assert_not_called()


# ---------------------------------------------------------------------------
# The agent's memory tools
# ---------------------------------------------------------------------------


@pytest.fixture
def tools(store, monkeypatch):
    """The memory tools with org memory refused for everyone, as for a viewer."""
    from chat.backend.agent.tools import memory_tool

    refused = json.dumps({"error": "refused", "code": "MEMORY_EDIT_DENIED"})
    monkeypatch.setattr(memory_tool, "_reject_edit", lambda _uid: refused)
    return memory_tool


def test_a_viewer_writes_and_reads_their_own_memory(tools):
    written = json.loads(tools.write_memory("personal", "Style", "Short answers.", user_id="alice"))
    assert written["action"] == "created"
    read = json.loads(tools.read_memory("personal", "Style", user_id="alice"))
    assert read["content"] == "Short answers."
    # The same person is still refused for org memory.
    assert json.loads(tools.write_memory("context", "Style", "x", user_id="alice"))["code"] == "MEMORY_EDIT_DENIED"


def test_one_persons_memory_is_not_anothers(tools):
    tools.write_memory("personal", "Style", "Short answers.", user_id="alice")

    assert json.loads(tools.read_memory("personal", "Style", user_id="bob"))["status"] == "not_found"
    assert json.loads(tools.list_memories("personal", user_id="bob"))["memories"] == []
    assert json.loads(tools.grep_memories("Short", "personal", user_id="bob"))["count"] == 0
    assert json.loads(tools.edit_memory("personal", "Style", "Short", "Long", user_id="bob"))["status"] == "not_found"
    assert json.loads(tools.delete_memory("personal", "Style", user_id="bob"))["status"] == "not_found"
    # Bob may use the same title, and Alice's entry is as she left it.
    assert json.loads(tools.write_memory("personal", "Style", "Long answers.", user_id="bob"))["action"] == "created"
    assert json.loads(tools.read_memory("personal", "Style", user_id="alice"))["content"] == "Short answers."


def test_write_append_edit_rename_delete(tools):
    tools.write_memory("personal", "Me", "On the payments team.", user_id="alice")
    assert json.loads(tools.write_memory("personal", "Me", "x", user_id="alice"))["status"] == "already_exists"
    assert json.loads(
        tools.write_memory("personal", "Me", "On the billing team.", overwrite=True, user_id="alice")
    )["action"] == "overwritten"

    tools.append_to_memory("personal", "Me", "Based in Montreal.", user_id="alice")
    assert json.loads(tools.read_memory("personal", "Me", user_id="alice"))["content"] == (
        "On the billing team.\nBased in Montreal."
    )
    # Appending to a title that does not exist creates it.
    tools.append_to_memory("personal", "Style", "Short answers.", user_id="alice")

    assert json.loads(tools.edit_memory("personal", "Me", "billing", "platform", user_id="alice"))["status"] == "ok"
    assert json.loads(tools.edit_memory("personal", "Me", "nowhere", "x", user_id="alice"))["status"] == "no_match"
    assert json.loads(tools.rename_memory("personal", "Me", new_title="About me", user_id="alice"))["status"] == "ok"
    assert json.loads(tools.read_memory("personal", "About me", user_id="alice"))["content"].startswith(
        "On the platform team."
    )
    assert json.loads(tools.delete_memory("personal", "Style", user_id="alice"))["status"] == "ok"
    titles = [m["title"] for m in json.loads(tools.list_memories("personal", user_id="alice"))["memories"]]
    assert titles == ["About me"]


def test_personal_tools_refuse_where_there_is_no_personal_memory(tools, monkeypatch):
    tools.write_memory("personal", "Style", "Short answers.", user_id="owner")
    calls = (
        lambda: tools.read_memory("personal", "Style", user_id="owner"),
        lambda: tools.list_memories("personal", user_id="owner"),
        lambda: tools.grep_memories("Short", "personal", user_id="owner"),
        lambda: tools.write_memory("personal", "New", "x", user_id="owner"),
        lambda: tools.append_to_memory("personal", "Style", "x", user_id="owner"),
        lambda: tools.edit_memory("personal", "Style", "Short", "Long", user_id="owner"),
        lambda: tools.rename_memory("personal", "Style", new_title="S", user_id="owner"),
        lambda: tools.delete_memory("personal", "Style", user_id="owner"),
    )
    for scope in (_slack_guest(monkeypatch), _background_run(), _aurora_run(monkeypatch)):
        with scope:
            for call in calls:
                result = json.loads(call())
                assert result == {"error": personal.NOT_AVAILABLE, "code": "unavailable"}
    # Nothing was changed by the refused calls.
    assert json.loads(tools.read_memory("personal", "Style", user_id="owner"))["content"] == "Short answers."


@pytest.fixture
def org_rows(tools, monkeypatch):
    """One org entry behind the memory tools' own connection."""
    cursor = MagicMock()

    @contextmanager
    def connection(*_a, **_k):
        yield cursor, MagicMock(), ORG

    monkeypatch.setattr(tools, "_memory_connection", connection)
    return cursor


def test_listing_every_category_adds_only_the_askers_own_entries(tools, org_rows, monkeypatch):
    org_rows.fetchall.return_value = [("Deploys", "runbook", "", "user", None, 10)]
    tools.write_memory("personal", "Style", "Short answers.", user_id="alice")

    def listed(user_id):
        return [(m["category"], m["title"]) for m in json.loads(tools.list_memories(user_id=user_id))["memories"]]

    assert listed("alice") == [("runbook", "Deploys"), ("personal", "Style")]
    assert listed("bob") == [("runbook", "Deploys")]
    with _slack_guest(monkeypatch):
        assert listed("alice") == [("runbook", "Deploys")]
    # A category filter stays within org memory.
    assert [m["category"] for m in json.loads(tools.list_memories("runbook", user_id="alice"))["memories"]] == ["runbook"]


def test_searching_every_category_adds_only_the_askers_own_matches(tools, org_rows):
    org_rows.fetchall.return_value = [("Deploys", "runbook", "Keep answers short in the channel.")]
    tools.write_memory("personal", "Style", "Short answers.", user_id="alice")

    def found(user_id):
        return [m["category"] for m in json.loads(tools.grep_memories("short", user_id=user_id))["matches"]]

    assert found("alice") == ["runbook", "personal"]
    assert found("bob") == ["runbook"]


def test_a_failed_personal_read_does_not_cost_the_org_listing(tools, org_rows, monkeypatch):
    org_rows.fetchall.return_value = [("Deploys", "runbook", "", "user", None, 10)]
    monkeypatch.setattr(personal, "tool_entries", MagicMock(side_effect=RuntimeError("db down")))
    assert json.loads(tools.list_memories(user_id="alice"))["count"] == 1


# ---------------------------------------------------------------------------
# The prompt
# ---------------------------------------------------------------------------


def test_the_prompt_writes_small_entries_in_full_and_lists_the_rest(store):
    store.create_entry(None, ORG, "alice", "Style", "Short answers {please}.", edited_by="user")
    store.create_entry(None, ORG, "alice", "Big", "x" * personal.PROMPT_BUDGET, "long notes", edited_by="user")
    store.create_entry(None, ORG, "bob", "Secret", "Bob only.", edited_by="user")

    prompt = personal.build_personal_memory("alice")
    assert "## personal/Style\nShort answers {{please}}." in prompt
    assert "- personal/Big  # long notes" in prompt
    assert "x" * 100 not in prompt
    assert "Bob only." not in prompt


def test_the_prompt_says_so_when_there_is_nothing_yet(store):
    prompt = personal.build_personal_memory("alice")
    assert prompt.startswith("PERSONAL MEMORY")
    assert "(This person has no personal memory yet.)" in prompt
