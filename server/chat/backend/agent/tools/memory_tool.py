"""
Memory Tools

Agent-callable tools for listing, reading, and writing org memory.
Memory lives in the same artifacts table but is scoped to memory categories
defined in services.memory.MEMORY_CATEGORIES.

Category "personal" is not org memory: it is the asker's own notes, kept in
their own table, and every tool hands it to services.memory.personal.

Reuses services/artifacts/store.py for persistence and versioning.
"""

import json
import logging
import re
from contextlib import contextmanager
from functools import wraps

from pydantic import BaseModel, Field

from services.memory import MEMORY_CATEGORIES, ALL_CATEGORIES, PROTECTED_ENTRIES, SYSTEM_CATEGORY
from services.memory import personal
from services.memory.personal import PERSONAL_CATEGORY
from services.artifacts.store import create_version
from utils.validation import strip_nul
from utils.db.connection_pool import db_pool
from utils.auth.stateless_auth import set_rls_context

logger = logging.getLogger(__name__)

_AGENT_WRITE_LIMIT = 500_000  # Max chars the agent can write in a single tool call
_CATEGORY_HELP = (
    ", ".join(sorted(MEMORY_CATEGORIES))
    + f", or {PERSONAL_CATEGORY} (the asker's own notes, which nobody else sees)"
)
_MAX_TITLE = 500
_GREP_MAX_RESULTS = 10
_GREP_SNIPPET_CHARS = 200

_NO_USER_CTX = json.dumps({"error": "No user context available."})
_NO_ORG_CTX = json.dumps({"error": "No organization context available."})


# ---------------------------------------------------------------------------
# Shared infrastructure
# ---------------------------------------------------------------------------


@contextmanager
def _memory_connection(user_id: str, operation: str):
    """Context manager that handles DB connection + RLS setup for memory ops.

    Yields (cursor, conn, org_id). Raises ValueError if user/org is missing.
    """
    if not user_id:
        raise ValueError("no_user")

    with db_pool.get_admin_connection() as conn:
        with conn.cursor() as cursor:
            org_id = set_rls_context(cursor, conn, user_id, log_prefix=f"[MemoryTool:{operation}]")
            if not org_id:
                raise ValueError("no_org")
            yield cursor, conn, org_id


# The tools here that change memory (_reject_edit guards each).
WRITE_TOOLS = frozenset({"write_memory", "append_to_memory", "edit_memory", "rename_memory", "delete_memory"})


def offered_tools(user_id: str | None, tools: list) -> list:
    """*tools*, less those that change memory in a run nobody's role stands behind: each call would be refused."""
    from utils.auth.connector_access import role_account

    if not user_id or role_account(user_id):
        return tools
    return [tool for tool in tools if tool.name not in WRITE_TOOLS]


def _validate_category(category: str, allow_empty: bool = False) -> str | None:
    """Validate category, return error JSON string if invalid, None if OK."""
    if allow_empty and not category:
        return None
    if not category or category not in ALL_CATEGORIES:
        return json.dumps({
            "error": f"Invalid category. Must be one of: {', '.join(ALL_CATEGORIES + (PERSONAL_CATEGORY,))}"
        })
    return None


def _validate_title(title: str) -> str | None:
    """Validate title, return error JSON string if invalid, None if OK."""
    if not title or not title.strip():
        return json.dumps({"error": "title is required."})
    if len(title.strip()) > _MAX_TITLE:
        return json.dumps({"error": "Title exceeds maximum length (500 chars)."})
    return None


def _validate_not_study(category: str, *titles: str) -> str | None:
    """Block a change to a monitor's study, or an entry that would take its place, outside that monitor's study run."""
    from services.actions.monitor_study import study_refusal

    refusal = study_refusal(*titles) if category == SYSTEM_CATEGORY else ""
    return json.dumps({"error": refusal}) if refusal else None


def _reject_edit(user_id: str | None) -> str | None:
    """JSON error when this person may not modify memory, else None."""
    if not user_id:
        return _NO_USER_CTX
    from utils.auth.stateless_auth import get_org_id_for_user
    from utils.auth.viewer_run import memory_edit_refusal

    org_id = get_org_id_for_user(user_id)
    # Missing org fails closed. The helper applies the Access-tab switches.
    if refusal := memory_edit_refusal(user_id, org_id):
        code, reason = refusal
        return json.dumps({"error": reason, "code": code})
    return None


def _error_response(e: ValueError) -> str:
    """Convert a ValueError from _memory_connection into a JSON response."""
    if str(e) == "no_user":
        return _NO_USER_CTX
    return _NO_ORG_CTX


def _validate_not_protected(category: str, title: str, operation: str) -> str | None:
    """Block renaming/deleting a protected entry, return error JSON if blocked.

    Mirrors the memory routes' guard. Protected entries (e.g. the Slack policy)
    are found by their (category, title) pair, so the agent renaming or deleting
    one would silently detach it from the injector and the seeder — Aurora would
    just stop applying the policy, with no error anywhere. Content and
    description stay freely editable, which is how the agent is meant to learn.
    """
    if (category, title.strip()) not in PROTECTED_ENTRIES:
        return None
    return json.dumps({
        "error": (
            f"'{category}/{title.strip()}' is a built-in memory entry and cannot be "
            f"{operation}. Edit its content or description instead."
        ),
        "code": "protected_entry",
    })


# ---------------------------------------------------------------------------
# list_memories
# ---------------------------------------------------------------------------


class ListMemoriesArgs(BaseModel):
    category: str = Field(
        default="",
        description=(
            f"Filter by category: {_CATEGORY_HELP}. "
            "Leave empty to list the organization's entries; personal notes are listed only for personal."
        ),
    )


def list_memories(category: str = "", user_id: str | None = None, **kwargs) -> str:
    """List memory entries for the org, optionally filtered by category."""
    if category == PERSONAL_CATEGORY:
        return personal.list_tool(user_id)
    if err := _validate_category(category, allow_empty=True):
        return err

    try:
        with _memory_connection(user_id, "list") as (cursor, conn, org_id):
            # Filter to specific category or all memory categories
            if category:
                cat_filter = "category = %s"
                params = (org_id, category)
            else:
                cat_filter = "category = ANY(%s)"
                params = (org_id, list(MEMORY_CATEGORIES))

            cursor.execute(
                f"""SELECT title, category, description, last_edited_by, updated_at, LENGTH(content) as content_length
                    FROM artifacts
                    WHERE org_id = %s AND {cat_filter}
                    ORDER BY category, updated_at DESC""",
                params,
            )
            rows = cursor.fetchall()

        entries = [
            {
                "title": row[0],
                "category": row[1],
                "description": row[2] or "",
                "last_edited_by": row[3],
                "updated_at": row[4].isoformat() if row[4] else None,
                "content_length": row[5] or 0,
            }
            for row in rows
        ]
        return json.dumps({"status": "ok", "count": len(entries), "memories": entries})

    except ValueError as e:
        return _error_response(e)
    except Exception:
        logger.exception("[MemoryTool] Failed to list memories")
        return json.dumps({"error": "Failed to list memories."})


# ---------------------------------------------------------------------------
# read_memory
# ---------------------------------------------------------------------------


class ReadMemoryArgs(BaseModel):
    category: str = Field(description=f"The memory category ({_CATEGORY_HELP})")
    title: str = Field(description="The exact title of the memory entry to read")
    offset: int = Field(default=0, description="Character offset to start reading from (for paginating large entries)")
    limit: int = Field(default=50000, description="Maximum number of characters to return (default 50000). Use with offset to paginate.")


def read_memory(category: str, title: str, offset: int = 0, limit: int = 50000, user_id: str | None = None, **kwargs) -> str:
    """Read one memory entry by category and title. Supports pagination via offset/limit for large documents."""
    if category == PERSONAL_CATEGORY:
        return personal.read_tool(user_id, title, offset, limit)
    if err := _validate_category(category):
        return err
    if err := _validate_title(title):
        return err

    try:
        with _memory_connection(user_id, "read") as (cursor, conn, org_id):
            cursor.execute(
                """SELECT content, description, last_edited_by, updated_at
                   FROM artifacts
                   WHERE org_id = %s AND category = %s AND title = %s""",
                (org_id, category, title.strip()),
            )
            row = cursor.fetchone()

        if not row:
            return json.dumps({
                "status": "not_found",
                "message": f"No memory entry '{title}' in category '{category}'.",
            })

        full_content = row[0] or ""
        total_length = len(full_content)
        chunk = full_content[offset:offset + limit]

        result = {
            "status": "ok",
            "category": category,
            "title": title.strip(),
            "content": chunk,
            "description": row[1] or "",
            "last_edited_by": row[2],
            "updated_at": row[3].isoformat() if row[3] else None,
            "total_length": total_length,
            "offset": offset,
            "returned_length": len(chunk),
            "has_more": offset + limit < total_length,
        }
        if offset + limit < total_length:
            result["next_offset"] = offset + limit

        return json.dumps(result)

    except ValueError as e:
        return _error_response(e)
    except Exception:
        logger.exception("[MemoryTool] Failed to read memory")
        return json.dumps({"error": "Failed to read memory."})


# ---------------------------------------------------------------------------
# write_memory
# ---------------------------------------------------------------------------


class WriteMemoryArgs(BaseModel):
    category: str = Field(description=f"The memory category ({_CATEGORY_HELP})")
    title: str = Field(description="Short descriptive title for this memory entry")
    content: str = Field(description="The full markdown content of the memory entry")
    description: str = Field(
        default="",
        description="One-line summary for the memory index (helps with future retrieval)",
    )
    overwrite: bool = Field(
        default=False,
        description="Set to true to replace an existing entry with the same title. If false and the title exists, the write is rejected.",
    )


def write_memory(
    category: str,
    title: str,
    content: str,
    description: str = "",
    overwrite: bool = False,
    user_id: str | None = None,
    session_id: str | None = None,
    system: bool = False,
    **kwargs,
) -> str:
    """Create a new memory entry, or overwrite an existing one (requires overwrite=true)."""
    # The Access tab's switches are about org memory. Personal notes are the asker's own.
    if category == PERSONAL_CATEGORY:
        return personal.write_tool(user_id, title, content, description, overwrite)
    # system writes (the incident index) are not the user editing memory.
    if not system and (err := _reject_edit(user_id)):
        return err
    if err := _validate_category(category):
        return err
    if err := _validate_title(title):
        return err
    if err := _validate_not_study(category, title):
        return err
    if not content or not content.strip():
        return json.dumps({"error": "content cannot be empty."})
    if len(content) > _AGENT_WRITE_LIMIT:
        return json.dumps({"error": "Content exceeds maximum length (500000 chars)."})

    content = strip_nul(content)
    try:
        with _memory_connection(user_id, "write") as (cursor, conn, org_id):
            # Check if entry already exists
            cursor.execute(
                """SELECT id FROM artifacts
                   WHERE org_id = %s AND category = %s AND title = %s""",
                (org_id, category, title.strip()),
            )
            existing = cursor.fetchone()

            if existing and not overwrite:
                return json.dumps({
                    "status": "already_exists",
                    "message": (
                        f"A memory entry '{title}' already exists in category '{category}'. "
                        "Use overwrite=true to replace it, or use append_to_memory / edit_memory "
                        "to modify the existing content."
                    ),
                })

            cursor.execute(
                """INSERT INTO artifacts
                       (org_id, user_id, title, content, category, description,
                        last_edited_by, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, 'agent', CURRENT_TIMESTAMP)
                   ON CONFLICT (org_id, category, title)
                   DO UPDATE SET content = EXCLUDED.content,
                                 description = EXCLUDED.description,
                                 user_id = EXCLUDED.user_id,
                                 last_edited_by = 'agent',
                                 updated_at = CURRENT_TIMESTAMP
                   RETURNING id""",
                (org_id, user_id, title.strip(), content,
                 category, description.strip() if description else None),
            )
            artifact_id = str(cursor.fetchone()[0])

            version = create_version(
                cursor, artifact_id, org_id, user_id, content,
                source="agent", session_id=session_id,
            )
            conn.commit()

        logger.info(f"[MemoryTool] Wrote memory '{category}/{title.strip()}' v{version} for org {org_id}")
        action = "overwritten" if existing else "created"
        return json.dumps({
            "status": "ok",
            "action": action,
            "message": f"Memory {action}: {category}/{title.strip()} (version {version}).",
            "version": version,
        })

    except ValueError as e:
        return _error_response(e)
    except Exception:
        logger.exception("[MemoryTool] Failed to write memory")
        return json.dumps({"error": "Failed to write memory."})


# ---------------------------------------------------------------------------
# append_to_memory
# ---------------------------------------------------------------------------


class AppendToMemoryArgs(BaseModel):
    category: str = Field(description=f"The memory category ({_CATEGORY_HELP})")
    title: str = Field(description="The exact title of the memory entry to append to")
    content: str = Field(description="Content to append at the end of the existing entry")
    description: str = Field(
        default="",
        description="Updated one-line summary for the memory index. If provided, replaces the existing description to reflect the new content.",
    )


def append_to_memory(
    category: str,
    title: str,
    content: str,
    description: str = "",
    user_id: str | None = None,
    session_id: str | None = None,
    skip_if_contains: str | None = None,
    system: bool = False,
    **kwargs,
) -> str:
    """Append content to an existing memory entry. Creates the entry if it doesn't
    exist, except in personal memory, where a missing note is one its owner deleted.

    skip_if_contains: optional idempotency marker. When set, the append is
    skipped (returning status "skipped") if the marker is already present in the
    existing content. The check runs *after* the row is locked FOR UPDATE, so
    concurrent appends can't both pass a pre-lock existence check and duplicate
    a line. Internal callers only (not exposed in the tool schema).
    """
    if category == PERSONAL_CATEGORY:
        return personal.append_tool(user_id, title, content, description)
    if not system and (err := _reject_edit(user_id)):
        return err
    if err := _validate_category(category):
        return err
    if err := _validate_title(title):
        return err
    if err := _validate_not_study(category, title):
        return err
    if not content or not content.strip():
        return json.dumps({"error": "content cannot be empty."})

    content = strip_nul(content)

    try:
        with _memory_connection(user_id, "append") as (cursor, conn, org_id):
            cursor.execute(
                """SELECT id, content FROM artifacts
                   WHERE org_id = %s AND category = %s AND title = %s
                   FOR UPDATE""",
                (org_id, category, title.strip()),
            )
            row = cursor.fetchone()

            if row:
                artifact_id = str(row[0])
                existing = row[1] or ""
                # Idempotency recheck under the lock: a concurrent task may have
                # appended this same marker between our caller's pre-check and
                # our acquiring the row lock. Bail rather than duplicate.
                if skip_if_contains and skip_if_contains in existing:
                    conn.commit()
                    return json.dumps({
                        "status": "skipped",
                        "message": f"Content already present ({skip_if_contains}); append skipped.",
                    })
                new_content = existing + "\n" + content if existing else content
            else:
                new_content = content
                artifact_id = None

            if len(new_content) > _AGENT_WRITE_LIMIT:
                return json.dumps({"error": "Resulting content would exceed 500KB limit."})

            if artifact_id:
                # Update content and optionally the description
                if description and description.strip():
                    cursor.execute(
                        """UPDATE artifacts
                           SET content = %s, description = %s, last_edited_by = 'agent', updated_at = CURRENT_TIMESTAMP
                           WHERE id = %s""",
                        (new_content, description.strip(), artifact_id),
                    )
                else:
                    cursor.execute(
                        """UPDATE artifacts
                           SET content = %s, last_edited_by = 'agent', updated_at = CURRENT_TIMESTAMP
                           WHERE id = %s""",
                        (new_content, artifact_id),
                    )
            else:
                cursor.execute(
                    """INSERT INTO artifacts
                           (org_id, user_id, title, content, category, description,
                            last_edited_by, updated_at)
                       VALUES (%s, %s, %s, %s, %s, %s, 'agent', CURRENT_TIMESTAMP)
                       RETURNING id""",
                    (org_id, user_id, title.strip(), new_content, category,
                     (description.strip() if description else new_content[:150].strip())),
                )
                artifact_id = str(cursor.fetchone()[0])

            version = create_version(
                cursor, artifact_id, org_id, user_id, new_content,
                source="agent", session_id=session_id,
            )
            conn.commit()

        logger.info(f"[MemoryTool] Appended to '{category}/{title.strip()}' v{version}")
        return json.dumps({
            "status": "ok",
            "message": f"Appended to {category}/{title.strip()} (version {version}).",
            "version": version,
        })

    except ValueError as e:
        return _error_response(e)
    except Exception:
        logger.exception("[MemoryTool] Failed to append to memory")
        return json.dumps({"error": "Failed to append to memory."})


# ---------------------------------------------------------------------------
# edit_memory
# ---------------------------------------------------------------------------


class EditMemoryArgs(BaseModel):
    category: str = Field(description=f"The memory category ({_CATEGORY_HELP})")
    title: str = Field(description="The exact title of the memory entry to edit")
    old_text: str = Field(description="The exact text to find in the entry (must match precisely)")
    new_text: str = Field(description="The replacement text (use empty string to delete the matched section)")


def edit_memory(
    category: str,
    title: str,
    old_text: str,
    new_text: str,
    user_id: str | None = None,
    session_id: str | None = None,
    system: bool = False,
    **kwargs,
) -> str:
    """Find and replace text within a memory entry. Like sed — surgical edits without rewriting."""
    if category == PERSONAL_CATEGORY:
        return personal.edit_tool(user_id, title, old_text, new_text)
    if not system and (err := _reject_edit(user_id)):
        return err
    if err := _validate_category(category):
        return err
    if err := _validate_title(title):
        return err
    if err := _validate_not_study(category, title):
        return err
    if not old_text:
        return json.dumps({"error": "old_text is required (the text to find and replace)."})

    new_text = strip_nul(new_text)
    try:
        with _memory_connection(user_id, "edit") as (cursor, conn, org_id):
            cursor.execute(
                """SELECT id, content FROM artifacts
                   WHERE org_id = %s AND category = %s AND title = %s
                   FOR UPDATE""",
                (org_id, category, title.strip()),
            )
            row = cursor.fetchone()

            if not row:
                return json.dumps({
                    "status": "not_found",
                    "message": f"No memory entry '{title}' in category '{category}'.",
                })

            artifact_id = str(row[0])
            existing = row[1] or ""

            if old_text not in existing:
                return json.dumps({
                    "status": "no_match",
                    "message": "old_text not found in the entry. Read the entry first to see its current content.",
                })

            # Reject ambiguous matches — agent must provide enough context for uniqueness
            if existing.count(old_text) > 1:
                return json.dumps({
                    "status": "ambiguous",
                    "message": f"old_text matches {existing.count(old_text)} locations. Include more surrounding context to make it unique.",
                })

            new_content = existing.replace(old_text, new_text, 1)

            if len(new_content) > _AGENT_WRITE_LIMIT:
                return json.dumps({"error": "Resulting content would exceed 500KB limit."})

            cursor.execute(
                """UPDATE artifacts
                   SET content = %s, last_edited_by = 'agent', updated_at = CURRENT_TIMESTAMP
                   WHERE id = %s""",
                (new_content, artifact_id),
            )

            version = create_version(
                cursor, artifact_id, org_id, user_id, new_content,
                source="agent", session_id=session_id,
            )
            conn.commit()

        logger.info(f"[MemoryTool] Edited '{category}/{title.strip()}' v{version}")
        return json.dumps({
            "status": "ok",
            "message": f"Edited {category}/{title.strip()} (version {version}).",
            "version": version,
        })

    except ValueError as e:
        return _error_response(e)
    except Exception:
        logger.exception("[MemoryTool] Failed to edit memory")
        return json.dumps({"error": "Failed to edit memory."})


# ---------------------------------------------------------------------------
# grep_memories
# ---------------------------------------------------------------------------


class GrepMemoriesArgs(BaseModel):
    query: str = Field(description="Search pattern — supports regex (e.g. 'redis.*timeout', '(5xx|500)'). Plain strings work too.")
    category: str = Field(
        default="",
        description=(
            f"Optionally limit search to a specific category: {_CATEGORY_HELP}. "
            "Leave empty to search the organization's memory; personal notes are searched only for personal, as plain text, not regex."
        ),
    )


def _with_personal_matches(grep_org):
    """Make grep_memories search the asker's own notes for category "personal".
    They are searched only then: a call that names no category returns org
    memory alone, so the category tells which calls carry a person's notes
    (``services.memory.saved_text``)."""
    @wraps(grep_org)
    def grep(query: str, category: str = "", user_id: str | None = None, **kwargs) -> str:
        text = (query or "").strip()
        if text and category == PERSONAL_CATEGORY:
            return personal.grep_tool(user_id, text)
        return grep_org(query, category, user_id, **kwargs)
    return grep


@_with_personal_matches
def grep_memories(
    query: str,
    category: str = "",
    user_id: str | None = None,
    **kwargs,
) -> str:
    """Search across all memory content using regex patterns. Like grep -ri across all entries."""
    if not query or not query.strip():
        return json.dumps({"error": "query is required."})
    if err := _validate_category(category, allow_empty=True):
        return err

    search_pattern = query.strip()

    try:
        with _memory_connection(user_id, "grep") as (cursor, conn, org_id):
            # Use PostgreSQL regex (~* = case-insensitive regex match)
            # Fall back to ILIKE if the pattern is invalid regex
            try:
                cursor.execute("SAVEPOINT regex_attempt")
                if category:
                    cursor.execute(
                        """SELECT title, category, content FROM artifacts
                           WHERE org_id = %s AND category = %s
                           AND content ~* %s
                           ORDER BY updated_at DESC
                           LIMIT %s""",
                        (org_id, category, search_pattern, _GREP_MAX_RESULTS),
                    )
                else:
                    cursor.execute(
                        """SELECT title, category, content FROM artifacts
                           WHERE org_id = %s AND category = ANY(%s)
                           AND content ~* %s
                           ORDER BY updated_at DESC
                           LIMIT %s""",
                        (org_id, list(MEMORY_CATEGORIES), search_pattern, _GREP_MAX_RESULTS),
                    )
                rows = cursor.fetchall()
                cursor.execute("RELEASE SAVEPOINT regex_attempt")
            except Exception as regex_err:
                # Invalid regex — roll back only the failed statement, preserving RLS context
                cursor.execute("ROLLBACK TO SAVEPOINT regex_attempt")
                logger.debug(f"[MemoryTool:grep] Regex failed, falling back to ILIKE: {regex_err}")
                if category:
                    cursor.execute(
                        """SELECT title, category, content FROM artifacts
                           WHERE org_id = %s AND category = %s
                           AND content ILIKE %s
                           ORDER BY updated_at DESC
                           LIMIT %s""",
                        (org_id, category, f"%{search_pattern}%", _GREP_MAX_RESULTS),
                    )
                else:
                    cursor.execute(
                        """SELECT title, category, content FROM artifacts
                           WHERE org_id = %s AND category = ANY(%s)
                           AND content ILIKE %s
                           ORDER BY updated_at DESC
                           LIMIT %s""",
                        (org_id, list(MEMORY_CATEGORIES), f"%{search_pattern}%", _GREP_MAX_RESULTS),
                    )
                rows = cursor.fetchall()

        if not rows:
            return json.dumps({
                "status": "ok",
                "count": 0,
                "matches": [],
                "message": f"No matches for '{search_pattern}' in memory.",
            })

        matches = []
        for row_title, row_cat, row_content in rows:
            content = row_content or ""
            # Find match position for snippet extraction
            try:
                match = re.search(search_pattern, content, re.IGNORECASE)
                idx = match.start() if match else -1
                match_len = (match.end() - match.start()) if match else len(search_pattern)
            except re.error:
                idx = content.lower().find(search_pattern.lower())
                match_len = len(search_pattern)

            if idx >= 0:
                start = max(0, idx - _GREP_SNIPPET_CHARS // 2)
                end = min(len(content), idx + match_len + _GREP_SNIPPET_CHARS // 2)
                snippet = content[start:end]
                if start > 0:
                    snippet = "..." + snippet
                if end < len(content):
                    snippet = snippet + "..."
            else:
                snippet = content[:_GREP_SNIPPET_CHARS]

            matches.append({
                "title": row_title,
                "category": row_cat,
                "snippet": snippet,
            })

        return json.dumps({
            "status": "ok",
            "count": len(matches),
            "matches": matches,
        })

    except ValueError as e:
        return _error_response(e)
    except Exception:
        logger.exception("[MemoryTool] Failed to grep memories")
        return json.dumps({"error": "Failed to search memories."})


# ---------------------------------------------------------------------------
# rename_memory
# ---------------------------------------------------------------------------


class RenameMemoryArgs(BaseModel):
    category: str = Field(description=f"The memory category ({_CATEGORY_HELP})")
    title: str = Field(description="The current exact title of the memory entry")
    new_title: str = Field(default="", description="New title for the entry (leave empty to keep current title)")
    new_description: str = Field(default="", description="New one-line summary for the memory index (leave empty to keep current)")


def rename_memory(
    category: str,
    title: str,
    new_title: str = "",
    new_description: str = "",
    user_id: str | None = None,
    system: bool = False,
    **kwargs,
) -> str:
    """Rename a memory entry's title and/or update its description without touching content."""
    if category == PERSONAL_CATEGORY:
        return personal.rename_tool(user_id, title, new_title, new_description)
    if not system and (err := _reject_edit(user_id)):
        return err
    if err := _validate_category(category):
        return err
    if err := _validate_title(title):
        return err
    if err := _validate_not_study(category, title, new_title):
        return err
    if new_title and (err := _validate_title(new_title)):
        return err
    if not new_title and not new_description:
        return json.dumps({"error": "Provide at least one of new_title or new_description."})
    # A description-only edit leaves the identity intact, so only a real rename is blocked.
    if new_title and new_title.strip() != title.strip():
        if err := _validate_not_protected(category, title, "renamed"):
            return err

    try:
        with _memory_connection(user_id, "rename") as (cursor, conn, org_id):
            sets, vals = [], []
            if new_title and new_title.strip():
                sets.append("title = %s")
                vals.append(new_title.strip())
            if new_description and new_description.strip():
                sets.append("description = %s")
                vals.append(new_description.strip())
            sets.append("updated_at = CURRENT_TIMESTAMP")

            vals.extend([org_id, category, title.strip()])
            cursor.execute(
                f"""UPDATE artifacts SET {', '.join(sets)}
                    WHERE org_id = %s AND category = %s AND title = %s
                    RETURNING id""",
                vals,
            )
            row = cursor.fetchone()
            conn.commit()

        if not row:
            return json.dumps({
                "status": "not_found",
                "message": f"No memory entry '{title}' in category '{category}'.",
            })

        final_title = new_title.strip() if new_title else title.strip()
        logger.info(f"[MemoryTool] Renamed '{category}/{title.strip()}' → '{final_title}'")
        return json.dumps({
            "status": "ok",
            "message": f"Renamed to {category}/{final_title}.",
        })

    except ValueError as e:
        return _error_response(e)
    except Exception:
        logger.exception("[MemoryTool] Failed to rename memory")
        return json.dumps({"error": "Failed to rename memory."})


# ---------------------------------------------------------------------------
# delete_memory
# ---------------------------------------------------------------------------


class DeleteMemoryArgs(BaseModel):
    category: str = Field(description=f"The memory category ({_CATEGORY_HELP})")
    title: str = Field(description="The exact title of the memory entry to delete")


def delete_memory(
    category: str,
    title: str,
    user_id: str | None = None,
    system: bool = False,
    **kwargs,
) -> str:
    """Permanently delete a memory entry."""
    if category == PERSONAL_CATEGORY:
        return personal.delete_tool(user_id, title)
    if not system and (err := _reject_edit(user_id)):
        return err
    if err := _validate_category(category):
        return err
    if err := _validate_title(title):
        return err
    if err := _validate_not_study(category, title):
        return err
    if err := _validate_not_protected(category, title, "deleted"):
        return err

    try:
        with _memory_connection(user_id, "delete") as (cursor, conn, org_id):
            cursor.execute(
                """DELETE FROM artifacts
                   WHERE org_id = %s AND category = %s AND title = %s
                   RETURNING id""",
                (org_id, category, title.strip()),
            )
            deleted = cursor.fetchone()
            conn.commit()

        if not deleted:
            return json.dumps({
                "status": "not_found",
                "message": f"No memory entry '{title}' in category '{category}'.",
            })

        logger.info(f"[MemoryTool] Deleted '{category}/{title.strip()}' for org")
        return json.dumps({
            "status": "ok",
            "message": f"Deleted {category}/{title.strip()}.",
        })

    except ValueError as e:
        return _error_response(e)
    except Exception:
        logger.exception("[MemoryTool] Failed to delete memory")
        return json.dumps({"error": "Failed to delete memory."})


# ---------------------------------------------------------------------------
# Shared tool builder — used by Celery background agents (collector, consolidation)
# ---------------------------------------------------------------------------


def build_memory_tools(user_id: str, session_id: str | None = None) -> list:
    """Build LangChain StructuredTools scoped to a user for background agents.

    Binds user_id/session_id via closures since there's no Flask request context
    in Celery. Returns all memory tools — the prompt guides which ones the agent uses.
    """
    from langchain_core.tools import StructuredTool

    def _list(category: str = "") -> str:
        return list_memories(category=category, user_id=user_id)

    def _read(category: str, title: str, offset: int = 0, limit: int = 50000) -> str:
        return read_memory(category=category, title=title, offset=offset, limit=limit, user_id=user_id)

    def _write(category: str, title: str, content: str, description: str = "", overwrite: bool = False) -> str:
        return write_memory(
            category=category, title=title, content=content,
            description=description, overwrite=overwrite,
            user_id=user_id, session_id=session_id,
        )

    def _append(category: str, title: str, content: str, description: str = "") -> str:
        return append_to_memory(
            category=category, title=title, content=content,
            description=description,
            user_id=user_id, session_id=session_id,
        )

    def _edit(category: str, title: str, old_text: str, new_text: str) -> str:
        return edit_memory(
            category=category, title=title, old_text=old_text, new_text=new_text,
            user_id=user_id, session_id=session_id,
        )

    def _delete(category: str, title: str) -> str:
        return delete_memory(category=category, title=title, user_id=user_id)

    def _rename(category: str, title: str, new_title: str = "", new_description: str = "") -> str:
        return rename_memory(
            category=category, title=title, new_title=new_title, new_description=new_description,
            user_id=user_id,
        )

    return [
        StructuredTool.from_function(
            func=_list,
            name="list_memories",
            description="List org memory entries, optionally filtered by category.",
            args_schema=ListMemoriesArgs,
        ),
        StructuredTool.from_function(
            func=_read,
            name="read_memory",
            description="Read the full content of a specific memory entry by category and title.",
            args_schema=ReadMemoryArgs,
        ),
        StructuredTool.from_function(
            func=_write,
            name="write_memory",
            description="Create or overwrite a memory entry. Use overwrite=true for rewrites and merge targets.",
            args_schema=WriteMemoryArgs,
        ),
        StructuredTool.from_function(
            func=_append,
            name="append_to_memory",
            description="Append content to an existing memory entry. Creates it if it doesn't exist (not in category 'personal': use write_memory for a new personal note). Pass description to update the index summary.",
            args_schema=AppendToMemoryArgs,
        ),
        StructuredTool.from_function(
            func=_edit,
            name="edit_memory",
            description="Find-and-replace within a memory entry. Use for surgical fixes without rewriting the whole entry.",
            args_schema=EditMemoryArgs,
        ),
        StructuredTool.from_function(
            func=_rename,
            name="rename_memory",
            description="Rename a memory entry's title and/or update its index description without touching content.",
            args_schema=RenameMemoryArgs,
        ),
        StructuredTool.from_function(
            func=_delete,
            name="delete_memory",
            description="Permanently delete a memory entry. Use after merging (delete the source) or for stale entries.",
            args_schema=DeleteMemoryArgs,
        ),
    ]
