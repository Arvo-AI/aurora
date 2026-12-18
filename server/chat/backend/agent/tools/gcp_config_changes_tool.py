"""`gcp_config_changes`: what changed in GCP, from the audit logs.

A configuration change shortly before an alert is a common cause of one, and
whether an investigation looked used to depend on the agent thinking to ask
the audit log with `gcloud`. This tool makes that one cheap call
(``chat/background/gcp_change_audit.py`` does the reading).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, Field

from chat.background import gcp_change_audit as audit

logger = logging.getLogger(__name__)

DESCRIPTION = (
    "Read configuration changes from the GCP audit logs (Admin Activity and System Event): who or "
    "what changed which resource, when, and what was set where the log says. Newest first, across "
    "every project the connection can see. When investigating an incident that may involve GCP, "
    "call this before other GCP reads, and leave 'after' unset: the change that caused an incident "
    "can be hours or days older than the alert, and the newest changes come back whatever their "
    "age (logs go back 400 days). A change before the alert is a candidate cause to confirm or "
    "rule out with other evidence, not a conclusion. Narrow with resource='checkout' (any "
    "resource whose name contains it) or project_id; look further back with before=<the oldest "
    "time you have seen>. People are shown by domain only. Read-only."
)


class GcpConfigChangesArgs(BaseModel):
    project_id: Optional[str] = Field(
        default=None, description="Read this project only. Default: every project the connection can see.",
    )
    resource: Optional[str] = Field(
        default=None,
        description="Only changes to resources whose name contains this text, for example a service name.",
    )
    before: Optional[str] = Field(
        default=None, description="Only changes at or before this ISO 8601 time. Default: now.",
    )
    after: Optional[str] = Field(
        default=None, description="Only changes at or after this ISO 8601 time. Default, and best for a first call: no lower limit.",
    )
    limit: int = Field(
        default=audit.DEFAULT_ROWS, description=f"How many changes to return, {audit.MAX_ROWS} at most.",
    )


def _time(value: Optional[str], name: str) -> Optional[datetime]:
    if not value or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{name} must be an ISO 8601 time, such as 2026-01-31T14:05:00Z.") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _name(value: Optional[str], name: str) -> str:
    value = (value or "").strip()
    if value and not audit.FILTER_TEXT.fullmatch(value):
        raise ValueError(f"{name} may hold letters, digits and . _ / : @ - only, 200 characters at most.")
    return value


def gcp_config_changes(
    project_id: Optional[str] = None,
    resource: Optional[str] = None,
    before: Optional[str] = None,
    after: Optional[str] = None,
    limit: int = audit.DEFAULT_ROWS,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """Configuration changes from the GCP audit logs, as rows of text."""
    if not user_id:
        return "Could not read the audit logs: no user context."
    try:
        until = _time(before, "before") or datetime.now(timezone.utc)
        since = _time(after, "after")
        project = _name(project_id, "project_id") or None
        wanted = _name(resource, "resource")
    except ValueError as exc:
        return str(exc)
    if since and since >= until:
        return "after must be earlier than before."
    rows = max(1, min(audit.MAX_ROWS, limit)) if type(limit) is int else audit.DEFAULT_ROWS
    return audit.render_data(audit.fetch_config_changes(user_id, until, project, since, wanted, rows))
