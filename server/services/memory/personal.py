"""Personal memory: notes that belong to one person.

Org memory (the ``artifacts`` table) is shared by everyone in the org. Personal
memory is the opposite: an entry is read and written only by the person it
belongs to, in the memory page and in the chats that person starts. It has its
own table, ``user_memories``, so no query on org memory can return it.

To the agent it is one more memory category, ``personal``: the memory tools
hand any call with that category to the functions here.

Who gets it (``personal_owner``): a person in their own chat. Not a Slack guest,
who runs under the id of whoever connected Slack; not a run Aurora started by
itself; not a background run (an RCA, an action), whose output the org reads
(a question by text is one, but only the asker gets its answer, and says there what to text them about);
not an incident's chat, which everyone with the incident reads and continues.
What Aurora writes in a chat stays part of that chat: whoever may read the chat
(the org's chat auditors, someone given its share link) reads what was quoted.
The Access tab's "can modify memories" switches are about org memory and do not
apply: a viewer may always edit their own notes.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Dict, List, Optional

import psycopg2

from utils.auth.stateless_auth import set_rls_context
from utils.db.connection_pool import db_pool
from utils.validation import strip_nul

logger = logging.getLogger(__name__)

from services.memory.saved_text import PERSONAL_CATEGORY, marked  # noqa: F401  (callers import the name)

MAX_ENTRIES = 200  # per person
MAX_CONTENT = 50_000  # characters in one entry
MAX_TITLE = 500
MAX_DESCRIPTION = 500
# Characters of personal memory written into the prompt in full. Entries past
# the budget are listed by title, and the agent reads them with read_memory.
PROMPT_BUDGET = 6_000
# The notes that do not fit are listed by title, and the list is bounded too.
LIST_BUDGET = 4_000
LIST_LINE = 200

_GREP_MAX_RESULTS = 10
_GREP_SNIPPET_CHARS = 200

COLUMNS = "id, title, description, content, last_edited_by, updated_at"

# Set by a task that has no chat run of its own (memory extraction): True or
# False is that task's answer, and the run state is not consulted, since a
# worker thread still holds the state of whatever ran on it last.
_TASK: ContextVar[Optional[bool]] = ContextVar("personal_memory_task", default=None)


class PersonalMemoryError(Exception):
    """A personal-memory write that cannot be done. ``code`` says which rule."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@contextmanager
def task_personal_memory(enabled: bool):
    """Decide personal memory for the work inside a task that is not a chat run.
    The task says whether the chat it works on was the person's own."""
    token = _TASK.set(bool(enabled))
    try:
        yield
    finally:
        _TASK.reset(token)


def asked_in_person(state) -> bool:
    """A web chat, or a text: a background run, but only its asker gets the answer."""
    return not getattr(state, "is_background", False) or getattr(state, "trigger_source", None) == "text"


def personal_owner(user_id: Optional[str]) -> Optional[str]:
    """The person whose personal memory this run may use, or None for nobody."""
    task = _TASK.get()
    if not user_id or task is False:
        return None
    from utils.auth.connector_access import pinned_roles, running_as_aurora
    from utils.cloud.cloud_utils import get_state_context, get_user_context

    # A Slack guest keeps the connector owner's id, and Aurora's own runs keep
    # the id of the account they belong to. Neither is that person asking.
    if pinned_roles() is not None or running_as_aurora():
        return None
    if task:
        return user_id
    if not asked_in_person(get_state_context()):
        return None
    session_id = get_user_context().get("session_id")
    if session_id and not own_private_chat(user_id, session_id):
        return None
    return user_id


def own_private_chat(user_id: str, session_id: str) -> bool:
    """False for a chat other people read and continue: an incident's, one
    that is not this person's, or one a thread outside the web chat still
    continues (a Slack thread's chat is kept under its connector owner, who can
    open it from their chat list). A turn sent on the web unlinks the thread:
    it finds no chat after that and starts another, so from then on the chat
    is its owner's alone. A chat with no row yet is a new one of
    theirs. A failed lookup counts as not theirs."""
    from utils.auth.viewer_run import CHAT_SCOPE_SQL

    try:
        with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
            if not set_rls_context(cursor, conn, user_id, log_prefix="[PersonalMemory:session]"):
                return False
            cursor.execute(
                f"""SELECT cs.user_id, {CHAT_SCOPE_SQL},
                           (cs.started_by_aurora OR (cs.ui_state->>'isBackground' = 'true'
                            OR COALESCE(cs.ui_state->'triggerMetadata'->>'source', '') <> '')
                            AND COALESCE(cs.ui_state->'triggerMetadata'->>'source', '') <> 'text') IS TRUE
                    FROM chat_sessions cs WHERE cs.id = %s""",
                (session_id,),
            )
            row = cursor.fetchone()
    except Exception:
        logger.exception("[PersonalMemory] Could not check who the chat belongs to")
        return False
    if row is None:
        return True
    owner_id, incident_linked, action_run, began_elsewhere = row
    return owner_id == user_id and not (incident_linked or action_run or began_elsewhere)


NOT_AVAILABLE = (
    "Personal memory is not available here: it is used only in a chat the person "
    "started themselves in Aurora, not in Slack, in an incident's chat or in a run "
    "Aurora started."
)


# ---------------------------------------------------------------------------
# Storage. Every function takes an open cursor with the org's RLS set, and
# filters on the owner itself: RLS only separates orgs.
# ---------------------------------------------------------------------------


def serialize(row) -> Dict:
    """Map a COLUMNS row to the shape the memory API returns for an entry."""
    return {
        "id": str(row[0]),
        "title": row[1],
        "category": PERSONAL_CATEGORY,
        "description": row[2],
        "content": row[3],
        "last_edited_by": row[4],
        "last_edited_by_name": None,
        "updated_at": row[5].isoformat() if row[5] else None,
        "is_protected": False,
    }


def list_entries(cursor, org_id: str, owner: str) -> List[Dict]:
    cursor.execute(
        f"""SELECT {COLUMNS} FROM user_memories
            WHERE org_id = %s AND user_id = %s
            ORDER BY updated_at DESC""",
        (org_id, owner),
    )
    return [serialize(row) for row in cursor.fetchall()]


_BY_ID = f"SELECT {COLUMNS} FROM user_memories WHERE org_id = %s AND user_id = %s AND id = %s"
_BY_TITLE = f"SELECT {COLUMNS} FROM user_memories WHERE org_id = %s AND user_id = %s AND title = %s"


def get_entry(cursor, org_id: str, owner: str, *, entry_id: str = "", title: str = "",
              lock: bool = False) -> Optional[Dict]:
    """One entry by id or by title, or None. ``lock`` holds the row until commit."""
    sql = _BY_ID if entry_id else _BY_TITLE
    cursor.execute(sql + (" FOR UPDATE" if lock else ""), (org_id, owner, entry_id or title))
    row = cursor.fetchone()
    return serialize(row) if row else None


def _clean_title(title: Optional[str]) -> str:
    """A title as stored and looked up: one line, single spaces. The prompt and
    the lists show titles on one line, and what they show must be readable back."""
    title = " ".join(strip_nul(title or "").split())
    if not title:
        raise PersonalMemoryError("invalid", "title is required")
    if len(title) > MAX_TITLE:
        raise PersonalMemoryError("invalid", f"Title exceeds maximum length ({MAX_TITLE} chars).")
    return title


def _clean_description(description: Optional[str]) -> Optional[str]:
    description = strip_nul(description or "").strip()
    if len(description) > MAX_DESCRIPTION:
        raise PersonalMemoryError(
            "too_large", f"A description holds at most {MAX_DESCRIPTION} characters."
        )
    return description or None


def _clean_content(content: Optional[str]) -> str:
    content = strip_nul(content or "").strip()
    if not content:
        raise PersonalMemoryError("invalid", "content cannot be empty")
    if len(content) > MAX_CONTENT:
        raise PersonalMemoryError(
            "too_large", f"A personal memory entry holds at most {MAX_CONTENT} characters."
        )
    return content


def lock_owner(cursor, org_id: str, owner: str) -> None:
    """Make this person's writes take turns until the transaction ends. A write
    that looks a title up and then creates it takes this first: a row lock
    holds nothing while the row does not exist yet."""
    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"user_memories:{org_id}:{owner}",))


def create_entry(cursor, org_id: str, owner: str, title: str, content: str,
                 description: str = "", *, edited_by: str) -> Dict:
    """Insert a new entry. Raises ``conflict`` when the title is taken."""
    title, content = _clean_title(title), _clean_content(content)
    description = _clean_description(description)
    # Two inserts at once must not both pass the count.
    lock_owner(cursor, org_id, owner)
    cursor.execute(
        "SELECT COUNT(*) FROM user_memories WHERE org_id = %s AND user_id = %s", (org_id, owner)
    )
    if cursor.fetchone()[0] >= MAX_ENTRIES:
        raise PersonalMemoryError(
            "full", f"Personal memory holds at most {MAX_ENTRIES} entries. Delete or merge some first."
        )
    cursor.execute(
        f"""INSERT INTO user_memories (org_id, user_id, title, description, content, last_edited_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (org_id, user_id, title) DO NOTHING
            RETURNING {COLUMNS}""",
        (org_id, owner, title, description, content, edited_by),
    )
    row = cursor.fetchone()
    if row is None:
        raise PersonalMemoryError("conflict", "A personal memory entry with this title already exists")
    return serialize(row)


def update_entry(cursor, org_id: str, owner: str, entry_id: str, *, edited_by: str,
                 title: Optional[str] = None, description: Optional[str] = None,
                 content: Optional[str] = None) -> Optional[Dict]:
    """Change the fields given. None when the entry is not this person's."""
    sets, values = ["last_edited_by = %s", "updated_at = CURRENT_TIMESTAMP"], [edited_by]
    if title is not None:
        sets.append("title = %s")
        values.append(_clean_title(title))
    if description is not None:
        sets.append("description = %s")
        values.append(_clean_description(description))
    if content is not None:
        sets.append("content = %s")
        values.append(_clean_content(content))
    try:
        cursor.execute(
            f"""UPDATE user_memories SET {', '.join(sets)}
                WHERE id = %s AND org_id = %s AND user_id = %s
                RETURNING {COLUMNS}""",
            (*values, entry_id, org_id, owner),
        )
    except psycopg2.errors.UniqueViolation as exc:
        raise PersonalMemoryError(
            "conflict", "A personal memory entry with this title already exists"
        ) from exc
    row = cursor.fetchone()
    return serialize(row) if row else None


def delete_entry(cursor, org_id: str, owner: str, entry_id: str) -> bool:
    cursor.execute(
        "DELETE FROM user_memories WHERE id = %s AND org_id = %s AND user_id = %s",
        (entry_id, org_id, owner),
    )
    return cursor.rowcount > 0


# ---------------------------------------------------------------------------
# The prompt
# ---------------------------------------------------------------------------


def _one_line(value: object, max_chars: int = 500) -> str:
    return " ".join(str(value or "").split())[:max_chars]


_PROMPT_HEADER = """PERSONAL MEMORY (category 'personal' in the memory tools):
Notes about the one person you are talking to. They are not part of the organization's memory, and they are used only in chats this person starts.
- Save to 'personal' what is about this person alone: how they want answers, their role and team, what they are working on, anything they ask you to remember for themselves ("I prefer...", "for me, always...").
- Save to an org category what is about the organization, its systems or how the team works, so that everyone gets it.
- This person may always edit their personal memory, even when they may not modify org memory. If an org memory write is refused, tell them, and offer to keep the note in their personal memory.
- list_memories and grep_memories return these notes only for category 'personal'.
- When they ask you to forget something, take it out with edit_memory. A note left with no text is deleted.
- What is below is all of it as it stands now. This person can change or delete a note themselves, on the Memory tab. A note you saved earlier in this chat that is not below is one they deleted: do not save it again and do not go on applying it, unless they ask for it again.
- Apply what is below to how you answer them. Do not repeat it to other people or post it where others read it unless they ask you to.
"""


def title_lines(entries: List[Dict]) -> List[str]:
    """One line a note, its title and what it is about, up to LIST_BUDGET
    characters in all; then how many are left out. For a prompt, which must
    stay bounded whatever a person has saved."""
    lines, used = [], 0
    for shown, entry in enumerate(entries):
        summary = _one_line(entry.get("description"))
        line = f"- personal/{entry['title']}"
        # The title is kept whole so it reads the note back; the summary gives way.
        line += f"  # {summary}"[:max(0, LIST_LINE - len(line))] if summary else ""
        if used + len(line) > LIST_BUDGET:
            lines.append(f"({len(entries) - shown} more: list_memories('personal') shows every title.)")
            break
        used += len(line)
        lines.append(line)
    return lines


def build_personal_memory(user_id: str) -> str:
    """The personal-memory part of the system prompt: how to use it, and this person's notes.

    The caller decides whether the run may have it (``personal_owner``).
    Newest entries are written in full up to PROMPT_BUDGET; the rest by title,
    up to LIST_BUDGET.
    """
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        org_id = set_rls_context(cursor, conn, user_id, log_prefix="[PersonalMemory:prompt]")
        if not org_id:
            return ""
        entries = list_entries(cursor, org_id, user_id)

    lines = [_PROMPT_HEADER]
    if not entries:
        lines.append("(This person has no personal memory yet.)")
    listed, used = [], 0
    for entry in entries:
        block = f"## personal/{_one_line(entry['title'])}\n{entry['content'] or ''}\n"
        if used + len(block) > PROMPT_BUDGET:
            listed.append(entry)
            continue
        used += len(block)
        lines.append(block)
    if listed:
        lines.append("Not shown in full. Read with read_memory('personal', title):")
        lines += title_lines(listed)
    # The prompt reaches the model as plain text, so a brace stays as written:
    # doubled, the model would read and quote a note that is not the one stored.
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The agent's memory tools, for category "personal". Each returns the JSON the
# org version of the tool returns, so the model sees one tool with one shape.
# ---------------------------------------------------------------------------


def _error(message: str, **extra) -> str:
    return json.dumps({"error": message, **extra})


def _not_found(title: str) -> str:
    return json.dumps({
        "status": "not_found",
        "message": f"No memory entry '{title}' in category '{PERSONAL_CATEGORY}'.",
    })


def _require_owner(user_id: Optional[str]) -> str:
    owner = personal_owner(user_id)
    if not owner:
        raise PersonalMemoryError("unavailable", NOT_AVAILABLE)
    return owner


@contextmanager
def _personal(user_id: Optional[str], operation: str):
    """Yield (cursor, conn, org_id, owner) for this person's personal memory."""
    owner = _require_owner(user_id)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cursor:
        org_id = set_rls_context(cursor, conn, owner, log_prefix=f"[PersonalMemory:{operation}]")
        if not org_id:
            raise PersonalMemoryError("unavailable", "No organization context available.")
        yield cursor, conn, org_id, owner


def _tool(operation: str):
    """Turn a refusal or a failure inside a personal tool into its JSON error,
    and mark every result as personal memory's, so no saved copy keeps it."""
    def decorate(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs) -> str:
            try:
                result = fn(*args, **kwargs)
            except PersonalMemoryError as exc:
                result = _error(exc.message, code=exc.code)
            except Exception:
                logger.exception("[PersonalMemory] Failed to %s", operation)
                result = _error(f"Failed to {operation} personal memory.")
            return marked(result)
        return wrapper
    return decorate


def tool_entries(user_id: Optional[str]) -> List[Dict]:
    """This person's entries in list_memories' row shape, or [] when they have none here."""
    if not personal_owner(user_id):
        return []
    with _personal(user_id, "list") as (cursor, _conn, org_id, owner):
        entries = list_entries(cursor, org_id, owner)
    return [
        {
            "title": e["title"],
            "category": PERSONAL_CATEGORY,
            "description": e["description"] or "",
            "last_edited_by": e["last_edited_by"],
            "updated_at": e["updated_at"],
            "content_length": len(e["content"] or ""),
        }
        for e in entries
    ]


@_tool("list")
def list_tool(user_id: Optional[str]) -> str:
    _require_owner(user_id)
    entries = tool_entries(user_id)
    return json.dumps({"status": "ok", "count": len(entries), "memories": entries})


@_tool("read")
def read_tool(user_id: Optional[str], title: str, offset: int = 0, limit: int = 50000) -> str:
    with _personal(user_id, "read") as (cursor, _conn, org_id, owner):
        entry = get_entry(cursor, org_id, owner, title=_clean_title(title))
    if not entry:
        return _not_found(title)
    full = entry["content"] or ""
    chunk = full[offset:offset + limit]
    result = {
        "status": "ok",
        "category": PERSONAL_CATEGORY,
        "title": entry["title"],
        "content": chunk,
        "description": entry["description"] or "",
        "last_edited_by": entry["last_edited_by"],
        "updated_at": entry["updated_at"],
        "total_length": len(full),
        "offset": offset,
        "returned_length": len(chunk),
        "has_more": offset + limit < len(full),
    }
    if result["has_more"]:
        result["next_offset"] = offset + limit
    return json.dumps(result)


@_tool("write")
def write_tool(user_id: Optional[str], title: str, content: str, description: str = "",
               overwrite: bool = False) -> str:
    title = _clean_title(title)
    with _personal(user_id, "write") as (cursor, conn, org_id, owner):
        lock_owner(cursor, org_id, owner)
        existing = get_entry(cursor, org_id, owner, title=title, lock=True)
        if existing and not overwrite:
            return json.dumps({
                "status": "already_exists",
                "message": (
                    f"A memory entry '{title}' already exists in category '{PERSONAL_CATEGORY}'. "
                    "Use overwrite=true to replace it, or use append_to_memory / edit_memory "
                    "to modify the existing content."
                ),
            })
        if existing:
            # A description that is not given again goes with the text it described.
            update_entry(cursor, org_id, owner, existing["id"], edited_by="agent",
                         content=content, description=description or "")
        else:
            create_entry(cursor, org_id, owner, title, content, description, edited_by="agent")
        conn.commit()
    action = "overwritten" if existing else "created"
    return json.dumps({
        "status": "ok",
        "action": action,
        "message": f"Memory {action}: {PERSONAL_CATEGORY}/{title}.",
    })


@_tool("append to")
def append_tool(user_id: Optional[str], title: str, content: str, description: str = "") -> str:
    title = _clean_title(title)
    addition = _clean_content(content)
    with _personal(user_id, "append") as (cursor, conn, org_id, owner):
        existing = get_entry(cursor, org_id, owner, title=title, lock=True)
        if existing:
            merged = f"{existing['content']}\n{addition}" if existing["content"] else addition
            update_entry(cursor, org_id, owner, existing["id"], edited_by="agent",
                         content=merged, description=description or None)
        else:
            # Appending is how a note thought to exist is added to. One that is
            # gone was deleted by its owner, and must not come back by its old title.
            return json.dumps({
                "status": "not_found",
                "message": (
                    f"No memory entry '{title}' in category '{PERSONAL_CATEGORY}'. If you saved it earlier, "
                    "this person has deleted it since: leave what it said out. Save what is new "
                    "with write_memory, under a title of its own."
                ),
            })
        conn.commit()
    return json.dumps({"status": "ok", "message": f"Appended to {PERSONAL_CATEGORY}/{title}."})


@_tool("edit")
def edit_tool(user_id: Optional[str], title: str, old_text: str, new_text: str) -> str:
    if not old_text:
        return _error("old_text is required (the text to find and replace).")
    with _personal(user_id, "edit") as (cursor, conn, org_id, owner):
        existing = get_entry(cursor, org_id, owner, title=_clean_title(title), lock=True)
        if not existing:
            return _not_found(title)
        current = existing["content"] or ""
        count = current.count(old_text)
        if count == 0:
            return json.dumps({
                "status": "no_match",
                "message": "old_text was not found in the entry. Read it first and match exactly.",
            })
        if count > 1:
            return json.dumps({
                "status": "ambiguous",
                "message": f"old_text matches {count} places. Include more surrounding text.",
            })
        changed = current.replace(old_text, new_text or "", 1)
        # Forgetting a note is an edit that takes its text away: there is no
        # delete tool in a chat, and a note cannot be stored empty.
        if changed.strip():
            # The description was written for the text as it was, and may
            # repeat what this edit took out in other words: it goes too.
            update_entry(cursor, org_id, owner, existing["id"], edited_by="agent", content=changed,
                         description="")
        else:
            delete_entry(cursor, org_id, owner, existing["id"])
        conn.commit()
    done = "Edited" if changed.strip() else "The edit left nothing in the note, so it was deleted:"
    return json.dumps({"status": "ok", "message": f"{done} {PERSONAL_CATEGORY}/{existing['title']}."})


@_tool("rename")
def rename_tool(user_id: Optional[str], title: str, new_title: str = "", new_description: str = "") -> str:
    if not (new_title or "").strip() and not (new_description or "").strip():
        return _error("Provide at least one of new_title or new_description.")
    with _personal(user_id, "rename") as (cursor, conn, org_id, owner):
        existing = get_entry(cursor, org_id, owner, title=_clean_title(title), lock=True)
        if not existing:
            return _not_found(title)
        updated = update_entry(
            cursor, org_id, owner, existing["id"], edited_by="agent",
            title=new_title if (new_title or "").strip() else None,
            description=new_description if (new_description or "").strip() else None,
        )
        conn.commit()
    return json.dumps({"status": "ok", "message": f"Renamed to {PERSONAL_CATEGORY}/{updated['title']}."})


@_tool("delete from")
def delete_tool(user_id: Optional[str], title: str) -> str:
    with _personal(user_id, "delete") as (cursor, conn, org_id, owner):
        existing = get_entry(cursor, org_id, owner, title=_clean_title(title))
        if not existing:
            return _not_found(title)
        delete_entry(cursor, org_id, owner, existing["id"])
        conn.commit()
    return json.dumps({"status": "ok", "message": f"Deleted {PERSONAL_CATEGORY}/{existing['title']}."})


def grep_matches(user_id: Optional[str], text: str) -> List[Dict]:
    """grep_memories' matches in this person's entries: [] when they have none here.

    The text is looked for as written, ignoring case, not as a regular
    expression: a pattern that backtracks would hold the tool's thread, and
    there is no statement timeout here as there is in the database.
    """
    if not personal_owner(user_id):
        return []
    with _personal(user_id, "grep") as (cursor, _conn, org_id, owner):
        entries = list_entries(cursor, org_id, owner)
    needle = text.lower()
    matches = []
    for entry in entries:
        content = entry["content"] or ""
        at = content.lower().find(needle)
        if at < 0 and needle not in entry["title"].lower():
            continue
        start = max(0, at - _GREP_SNIPPET_CHARS // 2)
        end = min(len(content), max(at, 0) + len(needle) + _GREP_SNIPPET_CHARS // 2)
        snippet = ("..." if start > 0 else "") + content[start:end] + ("..." if end < len(content) else "")
        matches.append({"title": entry["title"], "category": PERSONAL_CATEGORY, "snippet": snippet})
        if len(matches) >= _GREP_MAX_RESULTS:
            break
    return matches


@_tool("search")
def grep_tool(user_id: Optional[str], text: str) -> str:
    _require_owner(user_id)
    matches = grep_matches(user_id, text)
    if not matches:
        return json.dumps({
            "status": "ok", "count": 0, "matches": [],
            "message": f"No matches for '{text}' in memory.",
        })
    return json.dumps({"status": "ok", "count": len(matches), "matches": matches})
