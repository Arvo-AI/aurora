"""Personal memory: notes that belong to one person.

Org memory (the ``artifacts`` table) is shared by everyone in the org. Personal
memory is the opposite: an entry is read and written only by the person it
belongs to, in the memory page and in the chats that person starts. It has its
own table, ``user_memories``, so no query on org memory can return it.

To the agent it is one more memory category, ``personal``: the memory tools
hand any call with that category to the functions here.

Who gets it (``personal_owner``): a person in their own chat. Not a Slack guest,
who runs under the id of whoever connected Slack; not a run Aurora started by
itself; not a background run (an RCA, an action), whose output the org reads.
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

PERSONAL_CATEGORY = "personal"

MAX_ENTRIES = 200  # per person
MAX_CONTENT = 50_000  # characters in one entry
MAX_TITLE = 500
# Characters of personal memory written into the prompt in full. Entries past
# the budget are listed by title, and the agent reads them with read_memory.
PROMPT_BUDGET = 6_000

_GREP_MAX_RESULTS = 10
_GREP_SNIPPET_CHARS = 200

COLUMNS = "id, title, description, content, last_edited_by, updated_at"

_OFF: ContextVar[bool] = ContextVar("personal_memory_off", default=False)


class PersonalMemoryError(Exception):
    """A personal-memory write that cannot be done. ``code`` says which rule."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@contextmanager
def without_personal_memory():
    """Turn personal memory off for the work inside (a task with no run state)."""
    token = _OFF.set(True)
    try:
        yield
    finally:
        _OFF.reset(token)


def personal_owner(user_id: Optional[str]) -> Optional[str]:
    """The person whose personal memory this run may use, or None for nobody."""
    if not user_id or _OFF.get():
        return None
    from utils.auth.connector_access import pinned_roles, running_as_aurora
    from utils.cloud.cloud_utils import get_state_context

    # A Slack guest keeps the connector owner's id, and Aurora's own runs keep
    # the id of the account they belong to. Neither is that person asking.
    if pinned_roles() is not None or running_as_aurora():
        return None
    if getattr(get_state_context(), "is_background", False):
        return None
    return user_id


NOT_AVAILABLE = (
    "Personal memory is not available here: it is used only in a chat the person "
    "started themselves, not for a Slack guest or a run Aurora started."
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
    title = strip_nul(title or "").strip()
    if not title:
        raise PersonalMemoryError("invalid", "title is required")
    if len(title) > MAX_TITLE:
        raise PersonalMemoryError("invalid", f"Title exceeds maximum length ({MAX_TITLE} chars).")
    return title


def _clean_content(content: Optional[str]) -> str:
    content = strip_nul(content or "").strip()
    if not content:
        raise PersonalMemoryError("invalid", "content cannot be empty")
    if len(content) > MAX_CONTENT:
        raise PersonalMemoryError(
            "too_large", f"A personal memory entry holds at most {MAX_CONTENT} characters."
        )
    return content


def create_entry(cursor, org_id: str, owner: str, title: str, content: str,
                 description: str = "", *, edited_by: str) -> Dict:
    """Insert a new entry. Raises ``conflict`` when the title is taken."""
    title, content = _clean_title(title), _clean_content(content)
    # Serialise this person's inserts, so two at once cannot both pass the count.
    cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"user_memories:{org_id}:{owner}",))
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
        (org_id, owner, title, strip_nul(description or "").strip() or None, content, edited_by),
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
        values.append(strip_nul(description).strip() or None)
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
Notes about the one person you are talking to. Nobody else in the organization sees them, and they are used only in chats this person starts.
- Save to 'personal' what is about this person alone: how they want answers, their role and team, what they are working on, anything they ask you to remember for themselves ("I prefer...", "for me, always...").
- Save to an org category what is about the organization, its systems or how the team works, so that everyone gets it.
- This person may always edit their personal memory, even when they may not modify org memory. If an org memory write is refused, tell them, and offer to keep the note in their personal memory.
- Apply what is below to how you answer them. Do not repeat it to other people or post it where others read it unless they ask you to.
"""


def build_personal_memory(user_id: str) -> str:
    """The personal-memory part of the system prompt: how to use it, and this person's notes.

    The caller decides whether the run may have it (``personal_owner``).
    Newest entries are written in full up to PROMPT_BUDGET; the rest by title.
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
        content = entry["content"] or ""
        if used + len(content) > PROMPT_BUDGET:
            listed.append(entry)
            continue
        used += len(content)
        lines.append(f"## personal/{_one_line(entry['title'])}\n{content}\n")
    if listed:
        lines.append("Not shown in full. Read with read_memory('personal', title):")
        for entry in listed:
            summary = _one_line(entry["description"])
            lines.append(f"- personal/{_one_line(entry['title'])}" + (f"  # {summary}" if summary else ""))
    # LangChain reads {text} as a template variable.
    return "\n".join(lines).replace("{", "{{").replace("}", "}}")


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
    """Turn a refusal or a failure inside a personal tool into its JSON error."""
    def decorate(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs) -> str:
            try:
                return fn(*args, **kwargs)
            except PersonalMemoryError as exc:
                return _error(exc.message, code=exc.code)
            except Exception:
                logger.exception("[PersonalMemory] Failed to %s", operation)
                return _error(f"Failed to {operation} personal memory.")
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
            update_entry(cursor, org_id, owner, existing["id"], edited_by="agent",
                         content=content, description=description or None)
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
            create_entry(cursor, org_id, owner, title, addition,
                         description or addition[:150], edited_by="agent")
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
        update_entry(cursor, org_id, owner, existing["id"], edited_by="agent",
                     content=current.replace(old_text, new_text or "", 1))
        conn.commit()
    return json.dumps({"status": "ok", "message": f"Edited {PERSONAL_CATEGORY}/{existing['title']}."})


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
