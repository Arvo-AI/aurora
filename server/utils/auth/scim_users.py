"""SCIM 2.0 Users (RFC 7643/7644), as far as an IdP's provisioning needs them.

Parsing and database work only; ``routes/scim/scim_routes.py`` does the HTTP.
Every query carries the organization the caller's token belongs to.

Aurora keeps five things about a provisioned user: ``userName`` and
``externalId`` exactly as the IdP sent them, an email, a display name, and
whether the account exists. There is no inactive state: ``active: false``
removes the account, so every user this module returns is active.
"""

from __future__ import annotations

import re

from utils.auth import normalize_email
from utils.auth import saml_sso as sso

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"

MAX_PAGE = 200
DEFAULT_PAGE = 100
_TEXT_MAX = 255  # users.email and users.name are VARCHAR(255)

_COLUMNS = "id, email, name, scim_user_name, scim_external_id, created_at"
_FILTER_RE = re.compile(r'^\s*(userName|externalId)\s+eq\s+"((?:[^"\\]|\\.)*)"\s*$', re.IGNORECASE)
_WORK_EMAIL_PATH_RE = re.compile(r'^emails\[\s*type\s+eq\s+"work"\s*\]\.value$', re.IGNORECASE)
_CORE_PREFIX = USER_SCHEMA.lower() + ":"


class ScimError(Exception):
    """A refusal, in the shape RFC 7644 section 3.12 gives an error."""

    def __init__(self, status: int, detail: str, scim_type: str | None = None):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.scim_type = scim_type


def error_body(status: int, detail: str, scim_type: str | None = None) -> dict:
    body = {"schemas": [ERROR_SCHEMA], "status": str(status), "detail": detail}
    if scim_type:
        body["scimType"] = scim_type
    return body


def _conflict(detail: str) -> ScimError:
    return ScimError(409, detail, "uniqueness")


def _invalid(detail: str) -> ScimError:
    return ScimError(400, detail, "invalidValue")


# ---------------------------------------------------------------------------
# Representation
# ---------------------------------------------------------------------------

def to_resource(row, base_url: str, active: bool = True) -> dict:
    user_id, email, name, user_name, external_id, created_at = row
    resource = {
        "schemas": [USER_SCHEMA],
        "id": user_id,
        "userName": user_name or email,
        "active": active,
        "emails": [{"value": email, "type": "work", "primary": True}],
        "meta": {"resourceType": "User", "location": f"{base_url}/Users/{user_id}"},
    }
    if external_id:
        resource["externalId"] = external_id
    if name:
        resource["displayName"] = name
        resource["name"] = {"formatted": name}
    if created_at:
        resource["meta"]["created"] = created_at.isoformat() + "Z"
    return resource


def list_response(rows, total: int, start_index: int, base_url: str) -> dict:
    return {
        "schemas": [LIST_SCHEMA],
        "totalResults": total,
        "startIndex": start_index,
        "itemsPerPage": len(rows),
        "Resources": [to_resource(row, base_url) for row in rows],
    }


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def parse_filter(text: str | None) -> tuple[str, str] | None:
    """``userName eq "x"`` or ``externalId eq "x"``; None when there is no filter."""
    if text is None or not text.strip():
        return None
    match = _FILTER_RE.match(text)
    if not match:
        raise ScimError(400, 'Only userName eq "..." and externalId eq "..." filters are supported',
                        "invalidFilter")
    value = re.sub(r"\\(.)", r"\1", match.group(2))
    return match.group(1).lower(), value


def page_bounds(start_index, count) -> tuple[int, int]:
    def _int(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    # RFC 7644 3.4.2.4: a startIndex below 1 is 1, a negative count is 0.
    return max(1, _int(start_index, 1)), min(MAX_PAGE, max(0, _int(count, DEFAULT_PAGE)))


def find_users(cur, org_id: str, flt: tuple[str, str] | None, start_index: int, count: int):
    """``(total, rows)`` for one page of this organization's users."""
    where, params = "org_id = %s", [org_id]
    if flt and flt[0] == "username":
        # A member who was never provisioned is known by their email, so the
        # IdP finds and adopts them instead of creating a duplicate.
        where += (" AND (LOWER(scim_user_name) = %s"
                  " OR (scim_user_name IS NULL AND LOWER(email) = %s))")
        params += [flt[1].lower(), flt[1].lower()]
    elif flt:
        where += " AND scim_external_id = %s"
        params.append(flt[1])
    cur.execute(f"SELECT COUNT(*) FROM users WHERE {where}", params)
    total = cur.fetchone()[0]
    if not count or not total:
        return total, []
    cur.execute(
        f"SELECT {_COLUMNS} FROM users WHERE {where} ORDER BY created_at, id LIMIT %s OFFSET %s",
        [*params, count, start_index - 1],
    )
    return total, cur.fetchall()


def get_user(cur, org_id: str, user_id: str):
    cur.execute(f"SELECT {_COLUMNS} FROM users WHERE id = %s AND org_id = %s", (user_id, org_id))
    return cur.fetchone()


# ---------------------------------------------------------------------------
# Parsing what the IdP sends
# ---------------------------------------------------------------------------

def _text(value, what: str) -> str:
    if not isinstance(value, str):
        raise _invalid(f"{what} must be a string")
    return value.strip()


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    # Entra sends "True"/"False" unless its SCIM compliance flag is set.
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise _invalid("active must be true or false")


def _work_email(emails) -> str | None:
    """The work address, else the primary one, else the first."""
    if not isinstance(emails, list):
        return None
    entries = [e for e in emails if isinstance(e, dict) and isinstance(e.get("value"), str) and e["value"].strip()]
    for wanted in (lambda e: str(e.get("type", "")).lower() == "work", lambda e: e.get("primary") is True,
                   lambda e: True):
        for entry in entries:
            if wanted(entry):
                return entry["value"].strip()
    return None


def _set_name(changes: dict, parts: dict) -> None:
    for part, value in parts.items():
        if isinstance(part, str) and isinstance(value, str) and part.lower() in _NAME_PARTS:
            changes[_NAME_PARTS[part.lower()]] = value.strip()


_NAME_PARTS = {"givenname": "given", "familyname": "family", "formatted": "formatted"}
# Attribute (lower case) -> where it is kept, and how its value is read.
_READERS = {
    "active": ("active", lambda value, _: _bool(value)),
    "username": ("user_name", _text),
    "externalid": ("external_id", lambda value, what: _text(value, what) or None),
    "displayname": ("display", _text),
    **{f"name.{part}": (kept, _text) for part, kept in _NAME_PARTS.items()},
}


def _set_attribute(changes: dict, path: str, value) -> None:
    """Record one attribute. Attributes Aurora does not keep are ignored."""
    key = path.strip()
    if key.lower().startswith(_CORE_PREFIX):
        key = key[len(_CORE_PREFIX):]
    lowered = key.lower()
    if lowered in _READERS:
        kept, read = _READERS[lowered]
        changes[kept] = read(value, key)
    elif lowered == "name" and isinstance(value, dict):
        _set_name(changes, value)
    elif lowered == "emails":
        email = _work_email(value)
        if email:
            changes["email"] = email
    elif _WORK_EMAIL_PATH_RE.match(key):
        changes["email"] = _text(value, "emails")


def _set_members(changes: dict, members: dict) -> None:
    for key, value in members.items():
        if isinstance(key, str) and value is not None:
            _set_attribute(changes, key, value)


def parse_user(body) -> dict:
    """The attributes of a full user representation (POST)."""
    if not isinstance(body, dict):
        raise ScimError(400, "The request body must be a JSON object", "invalidSyntax")
    changes: dict = {}
    _set_members(changes, body)
    if not changes.get("user_name"):
        raise _invalid("userName is required")
    return changes


def _apply_operation(changes: dict, operation) -> None:
    if not isinstance(operation, dict):
        raise ScimError(400, "Each operation must be an object", "invalidSyntax")
    name = str(operation.get("op", "")).lower()
    path, value = operation.get("path"), operation.get("value")
    path = path.strip() if isinstance(path, str) else ""
    if name == "remove":
        # The only stored attribute that can be absent.
        if path.lower() == "externalid":
            changes["external_id"] = None
    elif name not in ("add", "replace"):
        raise ScimError(400, "op must be add, replace or remove", "invalidSyntax")
    elif path:
        _set_attribute(changes, path, value)
    elif isinstance(value, dict):
        _set_members(changes, value)
    else:
        raise ScimError(400, "An operation without a path needs an object value", "invalidSyntax")


def parse_patch(body) -> dict:
    """The attributes a PatchOp sets, from either form an IdP uses.

    ``{"op": "replace", "path": "active", "value": false}`` (Entra) and
    ``{"op": "replace", "value": {"active": false}}`` (no path) both work.
    """
    operations = body.get("Operations") if isinstance(body, dict) else None
    if not isinstance(operations, list) or not operations:
        raise ScimError(400, "A PatchOp needs a list of Operations", "invalidSyntax")
    changes: dict = {}
    for operation in operations:
        _apply_operation(changes, operation)
    return changes


def _name_from(changes: dict) -> str | None:
    display = changes.get("display") or changes.get("formatted") or ""
    # Some tenants map displayName to the sign-in name; that is not a person's name.
    if "@" in display:
        display = ""
    return sso.person_name(changes.get("given") or "", changes.get("family") or "", display)


def _is_email(text: str) -> bool:
    """One ``@``, no whitespace, and a dot inside the domain."""
    local, _, domain = text.partition("@")
    if not local or "@" in domain or any(c.isspace() for c in text):
        return False
    return "." in domain[1:-1]


def _checked_email(cur, org_id: str, raw: str) -> str:
    email = normalize_email(raw)
    if len(email) > _TEXT_MAX or not _is_email(email):
        raise _invalid("A user needs an email address: send a work email, or a userName that is one")
    # The same rule as SAML sign-in: this org may only hold addresses on a
    # domain it has proved it owns. Without it an org could take any address.
    if not sso.email_domain_verified(cur, org_id, email):
        raise _invalid(f"{sso.email_domain(email)} is not a verified domain of this organization")
    return email


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def create_user(cur, org_id: str, attrs: dict):
    """Create the account, or adopt the member who already has this email.

    Returns ``(row, created)``. The caller commits.
    """
    if attrs.get("active") is False:
        raise _invalid("Aurora has no inactive accounts: a user with active false is not created")
    user_name = attrs["user_name"]
    if len(user_name) > _TEXT_MAX:
        raise _invalid("userName is too long")
    email = _checked_email(cur, org_id, attrs.get("email") or user_name)

    cur.execute(
        "SELECT id, org_id, scim_user_name FROM users WHERE LOWER(email) = %s", (email,),
    )
    existing = cur.fetchall()
    mine = [r for r in existing if r[1] == org_id]
    if mine:
        user_id, _, linked_name = mine[0]
        if linked_name and linked_name.lower() != user_name.lower():
            raise _conflict("This email already belongs to a user with a different userName")
        # An existing member keeps their role, their password and their name.
        cur.execute(
            f"""UPDATE users SET scim_user_name = %s, scim_external_id = %s,
                                name = COALESCE(NULLIF(name, ''), %s)
                 WHERE id = %s AND org_id = %s RETURNING {_COLUMNS}""",
            (user_name, attrs.get("external_id"), _name_from(attrs), user_id, org_id),
        )
        return cur.fetchone(), False
    # Accounts are never moved between organizations.
    if existing:
        raise _conflict("This email already has an Aurora account outside this organization")

    user_id = sso.insert_idp_user(
        cur, org_id, email, _name_from(attrs), sso.new_member_role(cur, org_id),
        scim_user_name=user_name, scim_external_id=attrs.get("external_id"),
    )
    return get_user(cur, org_id, user_id), True


def update_user(cur, org_id: str, row, changes: dict):
    """Apply a patch's attributes; returns ``(row, changed_fields)``. The caller commits."""
    user_id, email, name, user_name, external_id, _ = row
    old = {"email": email, "name": name, "scim_user_name": user_name, "scim_external_id": external_id}
    new = dict(old)

    if "user_name" in changes:
        if not changes["user_name"] or len(changes["user_name"]) > _TEXT_MAX:
            raise _invalid("userName must be between 1 and 255 characters")
        new["scim_user_name"] = changes["user_name"]
    if "external_id" in changes:
        new["scim_external_id"] = changes["external_id"]
    if "email" in changes:
        new["email"] = _checked_email(cur, org_id, changes["email"])
    elif "user_name" in changes and user_name and user_name.lower() == email.lower():
        # The email was the userName (the IdP sends no separate address), so
        # a renamed userName is a renamed email.
        new["email"] = _checked_email(cur, org_id, changes["user_name"])
    new["name"] = _name_from(changes) or name

    changed = sorted(key for key in new if new[key] != old[key])
    if not changed:
        return row, []
    if "email" in changed:
        # users.email is unique by exact case only; compare as sign-in does.
        cur.execute("SELECT 1 FROM users WHERE LOWER(email) = %s AND id <> %s", (new["email"], user_id))
        if cur.fetchone():
            raise _conflict("This email already has an Aurora account")
    cur.execute(
        f"""UPDATE users SET email = %s, name = %s, scim_user_name = %s,
                            scim_external_id = %s, updated_at = NOW()
             WHERE id = %s AND org_id = %s RETURNING {_COLUMNS}""",
        (new["email"], new["name"], new["scim_user_name"], new["scim_external_id"], user_id, org_id),
    )
    return cur.fetchone(), changed
