"""incident.io investigation tools for RCA agent.

Provides six tools for RCA:
- list_incidentio_incidents: Find recent/related incidents for pattern analysis
- list_incidentio_alerts: Find recent alerts, then look one up by the id this returns
- get_incidentio_incident: Deep-dive a specific incident (status, roles, custom fields, timestamps)
- get_incidentio_timeline: Fetch timeline updates for an incident to understand sequence of events
- get_incidentio_alert: Look up an alert by incident.io alert id or source deduplication key
- get_incidentio_call_transcript: Read what responders said on the incident's Scribe calls
"""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from chat.backend.agent.utils.tool_output_cap import PASS_THROUGH_CHARS
from utils.auth.token_management import get_token_data

_ERR_NO_USER = json.dumps({"error": "No user context available"})
_ERR_NOT_CONNECTED = json.dumps({"error": "incident.io not connected"})
_ERR_INVALID_ID = json.dumps({"error": "Invalid incident_id"})
_ERR_INVALID_ALERT_ID = json.dumps({"error": "Invalid alert_id"})
_ERR_ALERT_NOT_FOUND = json.dumps({"error": "No incident.io alert found for that id"})

# incident.io alert ids are ULIDs. Anything else is a source-system key.
_INCIDENTIO_ALERT_ID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$", re.IGNORECASE)
# A non-ULID on a /{id} path is rejected (HTTP 400). A missing ULID is 404.
# Both mean "not this resource", so callers branch on the status, not the message.
_PATH_MISS = frozenset({400, 404})
# Source dedup keys go in a query param, never the path, so they get a looser cap.
_MAX_ALERT_ID_LEN = 1024
_DEDUP_PAGE_SIZE = 10
_ATTACHMENT_WORKERS = 5

logger = logging.getLogger(__name__)

INCIDENTIO_API_BASE = "https://api.incident.io/v2"
INCIDENTIO_TIMEOUT = 20
MAX_OUTPUT_SIZE = 500_000


class ListIncidentsArgs(BaseModel):
    """Arguments for list_incidentio_incidents."""
    status: Optional[str] = Field(
        default=None,
        description="Filter by status category: 'live', 'closed', 'declined'. Leave empty for all.",
    )
    severity: Optional[str] = Field(
        default=None,
        description="Filter by severity ID or name (e.g., 'critical', 'major').",
    )
    page_size: int = Field(
        default=25,
        description="Number of incidents to return (max 100).",
    )
    after: Optional[str] = Field(
        default=None,
        description="Pagination cursor from a previous response's 'next_cursor'. Use to fetch the next page.",
    )


class GetIncidentArgs(BaseModel):
    """Arguments for get_incidentio_incident."""
    incident_id: str = Field(description="The incident.io incident ID to retrieve.")


class GetTimelineArgs(BaseModel):
    """Arguments for get_incidentio_timeline."""
    incident_id: str = Field(description="The incident.io incident ID to get timeline for.")


class GetCallTranscriptArgs(BaseModel):
    """Arguments for get_incidentio_call_transcript."""
    incident_id: str = Field(description="The incident.io incident ID whose calls to read.")
    call_session_id: Optional[str] = Field(
        default=None,
        description="Leave empty to start at the first call. To read on, pass next.call_session_id from the previous result.",
    )
    after: Optional[str] = Field(
        default=None,
        description="Leave empty to start at the first call. To read on, pass next.after from the previous result.",
    )


class GetAlertArgs(BaseModel):
    """Arguments for get_incidentio_alert."""
    alert_id: str = Field(
        description=(
            "An incident.io alert id, or the source system's own alert id. "
            "Source ids (Site24x7 and others) are stored as the alert's deduplication key."
        ),
    )


class ListAlertsArgs(BaseModel):
    """Arguments for list_incidentio_alerts."""
    status: Optional[str] = Field(
        default=None,
        description="Filter by alert status: 'firing' or 'resolved'. Leave empty for both.",
    )
    page_size: int = Field(
        default=25,
        description="Number of alerts to return (max 50).",
    )
    after: Optional[str] = Field(
        default=None,
        description="Pagination cursor from a previous response's 'next_cursor'.",
    )


def _get_incidentio_credentials(user_id: str) -> Optional[str]:
    try:
        creds = get_token_data(user_id, "incidentio")
        if not creds:
            return None
        api_key = creds.get("api_key") or creds.get("token") or creds.get("access_token")
        return api_key if api_key else None
    except Exception as exc:
        logger.error("[INCIDENTIO-TOOL] Failed to get credentials: %s", exc)
        return None


def is_incidentio_connected(user_id: str) -> bool:
    return _get_incidentio_credentials(user_id) is not None


def _api_request(api_key: str, method: str, path: str, params: Optional[Dict] = None) -> Dict[str, Any]:
    import requests

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    url = f"{INCIDENTIO_API_BASE}{path}"
    try:
        resp = requests.request(method, url, headers=headers, params=params, timeout=INCIDENTIO_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except requests.exceptions.Timeout:
        return {"error": "Request to incident.io timed out"}
    except requests.exceptions.ConnectionError:
        return {"error": "Unable to reach incident.io API"}
    except requests.HTTPError as exc:
        # A 4xx/5xx Response is false, so a truthiness check would drop the status.
        status = exc.response.status_code if exc.response is not None else None
        messages = {
            401: "Authentication failed — API key may be invalid or expired",
            403: "API key lacks required permissions",
            404: "Resource not found",
        }
        message = messages.get(status, f"incident.io API error (HTTP {status})")
        # Callers branch on status_code so rewording a message cannot change control flow.
        return {"error": message, "status_code": status}


def _format_incident_summary(incident: Dict[str, Any]) -> Dict[str, Any]:
    """Distill an incident object into the fields useful for RCA."""
    severity = incident.get("severity") or {}
    inc_type = incident.get("incident_type") or {}
    roles = incident.get("incident_role_assignments") or []

    formatted_roles = []
    for r in roles[:10]:
        role_def = r.get("role", {})
        assignee = r.get("assignee", {})
        formatted_roles.append({
            "role": role_def.get("name", "unknown"),
            "assignee": assignee.get("name", "unassigned"),
        })

    custom_fields = []
    for cf in (incident.get("custom_field_entries") or [])[:20]:
        field_def = cf.get("custom_field", {})
        values = cf.get("values") or []
        val_labels = [v.get("label") or v.get("value_text") or str(v) for v in values[:3]]
        custom_fields.append({
            "field": field_def.get("name", "unknown"),
            "values": val_labels,
        })

    return {
        "id": incident.get("id"),
        # The number people know the incident by (INC-123); the API takes only the id.
        "reference": incident.get("reference"),
        "name": incident.get("name"),
        "status": incident.get("status"),
        "severity": severity.get("name") if isinstance(severity, dict) else str(severity),
        "type": inc_type.get("name") if isinstance(inc_type, dict) else str(inc_type),
        "summary": incident.get("summary") or "",
        "created_at": incident.get("created_at"),
        "updated_at": incident.get("updated_at"),
        "permalink": incident.get("permalink"),
        "roles": formatted_roles,
        "custom_fields": custom_fields,
        "duration_seconds": _calculate_duration(incident),
    }


def _calculate_duration(incident: Dict[str, Any]) -> Optional[int]:
    from datetime import datetime
    created = incident.get("created_at")
    closed = incident.get("closed_at")
    if not created:
        return None
    try:
        start = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if closed:
            end = datetime.fromisoformat(closed.replace("Z", "+00:00"))
        else:
            end = datetime.now(start.tzinfo)
        return int((end - start).total_seconds())
    except Exception:
        return None


def _truncatable_items(data: Any) -> Optional[list]:
    """The list a caller can shorten without breaking the JSON around it."""
    if not isinstance(data, dict):
        return None
    for key in ("incidents", "matches", "alerts"):
        items = data.get(key)
        if isinstance(items, list):
            return items
    return None


def _truncate_output(data: Any) -> str:
    output = json.dumps(data, default=str)
    if len(output) <= MAX_OUTPUT_SIZE:
        return output
    items = _truncatable_items(data)
    # A mid-string cut drops the closing brace, so only slice when there is no list to shrink.
    if items is None:
        return output[:MAX_OUTPUT_SIZE]
    while items and len(json.dumps(data, default=str)) > MAX_OUTPUT_SIZE:
        items.pop()
    data["truncated"] = True
    data["total_returned"] = len(items)
    return json.dumps(data, default=str)


def list_incidentio_incidents(
    status: Optional[str] = None,
    severity: Optional[str] = None,
    page_size: int = 25,
    after: Optional[str] = None,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """List incidents from incident.io. Use 'after' cursor to paginate through large result sets."""
    if not user_id:
        return _ERR_NO_USER

    api_key = _get_incidentio_credentials(user_id)
    if not api_key:
        return _ERR_NOT_CONNECTED

    page_size = min(max(page_size, 1), 100)
    params: Dict[str, Any] = {"page_size": page_size}
    if status:
        params["status_category[one_of]"] = status
    if severity:
        params["severity[one_of]"] = severity
    if after:
        params["after"] = after

    result = _api_request(api_key, "GET", "/incidents", params=params)
    if "error" in result:
        return json.dumps(result)

    incidents = result.get("incidents") or []
    summaries = [_format_incident_summary(inc) for inc in incidents]

    pagination = result.get("pagination_meta") or {}
    output: Dict[str, Any] = {
        "incidents": summaries,
        "total_returned": len(summaries),
    }
    if pagination.get("after"):
        output["next_cursor"] = pagination["after"]
        output["has_more"] = True
    else:
        output["has_more"] = False
    if "total_record_count" in pagination:
        output["total_count"] = pagination["total_record_count"]

    return _truncate_output(output)


_ALERT_STATUSES = frozenset({"firing", "resolved"})


def _alert_list_item(alert: Dict[str, Any]) -> Dict[str, Any]:
    """The fields needed to pick an alert and then call get_incidentio_alert."""
    return {
        "id": alert.get("id"),
        "title": alert.get("title"),
        "status": alert.get("status"),
        "deduplication_key": alert.get("deduplication_key"),
        "source_url": alert.get("source_url"),
        "alert_source_id": alert.get("alert_source_id"),
        "created_at": alert.get("created_at"),
        "resolved_at": alert.get("resolved_at"),
    }


def list_incidentio_alerts(
    status: Optional[str] = None,
    page_size: int = 25,
    after: Optional[str] = None,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """List incident.io alerts. Pass an id from the result to get_incidentio_alert."""
    if not user_id:
        return _ERR_NO_USER

    api_key = _get_incidentio_credentials(user_id)
    if not api_key:
        return _ERR_NOT_CONNECTED

    # The alerts list caps at 50, unlike the incidents list.
    page_size = min(max(page_size, 1), 50)
    params: Dict[str, Any] = {"page_size": page_size}
    if status:
        status = status.strip().lower()
        if status not in _ALERT_STATUSES:
            return json.dumps({"error": "Invalid status. Use 'firing' or 'resolved'."})
        params["status[one_of]"] = status
    if after:
        params["after"] = after

    result = _api_request(api_key, "GET", "/alerts", params=params)
    if "error" in result:
        return json.dumps(result)

    raw_alerts = result.get("alerts") or []
    alerts = [item for item in raw_alerts if isinstance(item, dict)]
    cursor = (result.get("pagination_meta") or {}).get("after")
    output: Dict[str, Any] = {
        "alerts": [_alert_list_item(alert) for alert in alerts],
        "total_returned": len(alerts),
    }
    # incident.io sends `after` on the last page too, so a short page is the end.
    if cursor and len(raw_alerts) >= page_size:
        output["next_cursor"] = cursor
        output["has_more"] = True
    else:
        output["has_more"] = False
    return _truncate_output(output)


def get_incidentio_incident(
    incident_id: str,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """Get full details of a specific incident.io incident for deep-dive investigation."""
    if not user_id:
        return _ERR_NO_USER

    api_key = _get_incidentio_credentials(user_id)
    if not api_key:
        return _ERR_NOT_CONNECTED

    if not incident_id or len(incident_id) > 100:
        return _ERR_INVALID_ID

    result = _api_request(api_key, "GET", f"/incidents/{incident_id}")
    if "error" in result:
        # Alert ids 404 here and non-ULID source ids 400. The alert tool takes both.
        if result.get("status_code") in _PATH_MISS:
            result = {
                **result,
                "error": (
                    f"{result['error']}. If this is an alert id or a source-system "
                    "alert id (for example Site24x7), use get_incidentio_alert."
                ),
            }
        return json.dumps(result)

    incident = result.get("incident") or result
    summary = _format_incident_summary(incident)

    # Include additional detail not in the list view
    summary["timestamps"] = {
        "created_at": incident.get("created_at"),
        "updated_at": incident.get("updated_at"),
        "closed_at": incident.get("closed_at"),
        "last_activity_at": incident.get("last_activity_at"),
    }
    summary["workload_minutes"] = incident.get("workload_minutes_total")
    summary["slack_channel"] = (incident.get("slack_channel_name") or
                                 (incident.get("incident_channel") or {}).get("name"))

    return _truncate_output(summary)


def _attribute_value(raw: Any) -> str:
    """Label from an alert attribute, including a short multi-select."""
    if isinstance(raw, dict):
        return str(raw.get("label") or raw.get("literal") or "")
    if isinstance(raw, list):
        labels = [
            str(item.get("label") or item.get("literal") or "")
            for item in raw[:5]
            if isinstance(item, dict)
        ]
        return ", ".join(label for label in labels if label)
    return ""


def _format_alert(alert: Dict[str, Any]) -> Dict[str, Any]:
    """Distill an alert the same way an incident summary drops unused fields."""
    attributes = []
    for attr in (alert.get("attributes") or [])[:20]:
        if not isinstance(attr, dict):
            continue
        name = (attr.get("attribute") or {}).get("name")
        if name:
            # Multi-value attributes come back under `array_value`, not `value`.
            raw = attr.get("value")
            if raw is None:
                raw = attr.get("array_value")
            attributes.append({"name": name, "value": _attribute_value(raw)})

    description = alert.get("description") or ""
    if isinstance(description, str) and len(description) > 4000:
        description = description[:4000] + "... [truncated]"

    return {
        "id": alert.get("id"),
        "title": alert.get("title"),
        "description": description,
        "status": alert.get("status"),
        "deduplication_key": alert.get("deduplication_key"),
        "source_url": alert.get("source_url"),
        "alert_source_id": alert.get("alert_source_id"),
        "created_at": alert.get("created_at"),
        "updated_at": alert.get("updated_at"),
        "resolved_at": alert.get("resolved_at"),
        "alert_group_ids": alert.get("alert_group_ids") or [],
        "attributes": attributes,
    }


def _alert_with_incidents(api_key: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """Formatted alert plus the incidents it is attached to. One page is enough."""
    item = _format_alert(alert)
    if not item.get("id"):
        return item
    result = _api_request(
        api_key, "GET", "/incident_alerts",
        params={"alert_id": item["id"], "page_size": 25},
    )
    # The alert is still useful when the attachment lookup fails.
    if "error" in result:
        item["incidents_error"] = result["error"]
        return item

    incidents = []
    for link in (result.get("incident_alerts") or [])[:25]:
        if not isinstance(link, dict):
            continue
        incident = link.get("incident") or {}
        if not incident.get("id"):
            continue
        # IncidentSlimV2 carries status_category only, no status name.
        incidents.append({
            "id": incident.get("id"),
            "name": incident.get("name"),
            "reference": incident.get("reference"),
            "status_category": incident.get("status_category"),
        })
    item["incidents"] = incidents
    return item


def _alert_by_id(api_key: str, alert_id: str):
    """(alert, error_json). A miss is (None, None) so the caller can try the dedup key."""
    # Source ids are not ULIDs. Putting one on the path 400s and hides the search.
    if not _INCIDENTIO_ALERT_ID.fullmatch(alert_id):
        return None, None
    direct = _api_request(api_key, "GET", f"/alerts/{alert_id}")
    if "error" not in direct:
        body = direct.get("alert")
        if isinstance(body, dict) and body.get("id"):
            return body, None
        return None, None
    # 404/400: not this alert. Auth and transport errors are final.
    if direct.get("status_code") in _PATH_MISS:
        return None, None
    return None, json.dumps(direct)


def _alerts_by_dedup_key(api_key: str, alert_id: str):
    """One alert, or a JSON payload when the key misses, errors, or matches several."""
    listed = _api_request(
        api_key, "GET", "/alerts",
        params={"page_size": _DEDUP_PAGE_SIZE, "deduplication_key[is]": alert_id},
    )
    if "error" in listed:
        return json.dumps(listed)
    matches = [item for item in (listed.get("alerts") or []) if isinstance(item, dict)]
    if not matches:
        return _ERR_ALERT_NOT_FOUND
    # One source key on one alert source is the normal case.
    if len(matches) == 1:
        return matches[0]
    # incident.io sends `after` on the last page too, so a short page is the end.
    has_more = (
        len(matches) >= _DEDUP_PAGE_SIZE
        and bool((listed.get("pagination_meta") or {}).get("after"))
    )
    # One attachment lookup per match; run them together so a slow API is not 10x slower.
    with ThreadPoolExecutor(max_workers=_ATTACHMENT_WORKERS) as pool:
        enriched = list(pool.map(lambda item: _alert_with_incidents(api_key, item), matches))
    return _truncate_output({
        "matches": enriched,
        "total_returned": len(matches),
        "matched_on": "deduplication_key",
        "has_more": has_more,
    })


def get_incidentio_alert(
    alert_id: str,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """Look up an incident.io alert by its id or by a source-system deduplication key."""
    if not user_id:
        return _ERR_NO_USER

    api_key = _get_incidentio_credentials(user_id)
    if not api_key:
        return _ERR_NOT_CONNECTED

    alert_id = (alert_id or "").strip()
    # Control characters are never part of an id and would break the request.
    too_long = len(alert_id) > _MAX_ALERT_ID_LEN
    if not alert_id or too_long or any(ord(char) < 32 for char in alert_id):
        return _ERR_INVALID_ALERT_ID

    alert, error = _alert_by_id(api_key, alert_id)
    if error:
        return error
    # Not an incident.io alert id — source ids live on the deduplication key.
    if alert is None:
        found = _alerts_by_dedup_key(api_key, alert_id)
        if isinstance(found, str):
            return found
        alert = found

    return _truncate_output(_alert_with_incidents(api_key, alert))


def get_incidentio_timeline(
    incident_id: str,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """Get timeline/updates for an incident to understand the sequence of events and decisions."""
    if not user_id:
        return _ERR_NO_USER

    api_key = _get_incidentio_credentials(user_id)
    if not api_key:
        return _ERR_NOT_CONNECTED

    if not incident_id or len(incident_id) > 100:
        return _ERR_INVALID_ID

    result = _api_request(api_key, "GET", "/incident_updates", params={"incident_id": incident_id})
    if "error" in result:
        return json.dumps(result)

    updates = result.get("incident_updates") or []
    formatted = []
    for u in updates[:50]:
        formatted.append({
            "id": u.get("id"),
            "message": u.get("message") or u.get("new_value") or "",
            "created_at": u.get("created_at"),
            "updater": (u.get("updater") or {}).get("name", "system"),
            "new_status": u.get("new_incident_status", {}).get("name") if u.get("new_incident_status") else None,
            "new_severity": u.get("new_severity", {}).get("name") if u.get("new_severity") else None,
        })

    return _truncate_output({
        "incident_id": incident_id,
        "updates": formatted,
        "total_returned": len(formatted),
    })


# Call transcripts. A long call can run to thousands of entries, so one tool call
# returns at most a budget of speech and a `next` cursor to read on from.
_TRANSCRIPT_PAGE_SIZE = 250  # API maximum
# The whole result must pass cap_tool_output untouched: above PASS_THROUGH_CHARS
# the agent gets a summary instead of the words, and a cursor past what it read.
# The margin holds the incident id, the notes, the cursor and an error.
_TRANSCRIPT_CHAR_BUDGET = PASS_THROUGH_CHARS - 4_000
_TRANSCRIPT_MAX_REQUESTS = 10
_CALL_SESSIONS_MAX_PAGES = 4  # 1,000 calls; each restart of a call is a new one
_MAX_ENTRY_CHARS = 4_000
_MAX_NAME_CHARS = 100
_MAX_API_ID_LEN = 100

_TRANSCRIPT_ERRORS = {
    402: "incident.io refused for billing: the organization has no credits left for this feature",
    403: (
        "The incident.io API key cannot read call transcripts. It needs the "
        "'View call sessions and the transcripts Scribe captured for them' permission, "
        "and access to private incidents to read a private incident's calls. "
        "Add it to the key in incident.io (Settings, API keys), or create a key with it "
        "and reconnect incident.io in Aurora."
    ),
}
_NO_CALLS_NOTE = "No call with Scribe was recorded for this incident; a call held without Scribe would not appear."
_EMPTY_CALLS_NOTE = (
    "The calls have no transcript: Scribe may not have joined them, "
    "or the organization has turned off viewing transcripts."
)
_MORE_NOTE = "This is not the whole transcript. Call again with next.call_session_id and next.after to read on."
_LIVE_NOTE = "The latest call is still going, so more may be said after this. Call again later to read it."
_CUT_MARK = " [cut: the rest of this entry is not available]"


def _is_api_id(value: Any) -> bool:
    """An incident.io id: short, printable, no whitespace."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= _MAX_API_ID_LEN
        and value.isprintable()
        and not any(ch.isspace() for ch in value)
    )


def _transcript_error(result: Dict[str, Any]) -> Dict[str, Any]:
    """The API error, with the permission and credit failures spelled out."""
    status = result.get("status_code")
    if status in _TRANSCRIPT_ERRORS:
        return {"error": _TRANSCRIPT_ERRORS[status], "status_code": status}
    return result


def _transcript_line(entry: Dict[str, Any]) -> str:
    """One entry as '[timestamp] Speaker: what they said'."""
    name = str(entry.get("participant_name") or "Unknown")[:_MAX_NAME_CHARS]
    if entry.get("medium") == "call_chat":
        name += " (in-call chat)"
    content = str(entry.get("content") or "")
    if len(content) > _MAX_ENTRY_CHARS:
        content = content[:_MAX_ENTRY_CHARS] + _CUT_MARK
    # incident.io stamps microseconds; seconds are enough and every line is shorter.
    stamp = str(entry.get("timestamp") or "?")
    whole, dot, fraction = stamp.partition(".")
    if dot and fraction[:-1].isdigit() and fraction.endswith("Z"):
        stamp = whole + "Z"
    return f"[{stamp}] {name}: {content}"


class _TranscriptReader:
    """Reads transcript entries within one tool call's request and size budget."""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.chars_left = _TRANSCRIPT_CHAR_BUDGET
        self.requests_left = _TRANSCRIPT_MAX_REQUESTS
        self.error: Optional[Dict[str, Any]] = None

    def read_call(self, session_id: str, after: Optional[str]):
        """Lines of one call from after on, as (lines, done, resume_after).

        done is false when the budget ran out or a request failed; reading on
        resumes after the entry id resume_after (None: from the call's start).
        """
        lines: list = []
        while self.requests_left > 0:
            self.requests_left -= 1
            params: Dict[str, Any] = {"call_session_id": session_id, "page_size": _TRANSCRIPT_PAGE_SIZE}
            if after:
                params["after"] = after
            page = _api_request(self.api_key, "GET", "/call_transcript_entries", params=params)
            if "error" in page:
                self.error = page
                return lines, False, after
            for entry in page.get("call_transcript_entries") or []:
                line = _transcript_line(entry)
                # Measured as it is sent, with its ", " separator.
                size = _json_len(line) + 2
                if size >= self.chars_left:
                    self.chars_left = 0
                    return lines, False, after
                lines.append(line)
                self.chars_left -= size
                after = entry.get("id") or after
            # The API says to page until `after` is gone, not until a short page.
            following = (page.get("pagination_meta") or {}).get("after")
            if not following:
                return lines, True, None
            after = following
        return lines, False, after

    def read_calls(self, sessions: list, after: Optional[str]):
        """Read sessions in order from the first, as (calls, next or None)."""
        calls = []
        for session in sessions:
            # The call's own fields count too; a call that does not fit is left for next time.
            self.chars_left -= _json_len(_call_summary(session, [])) + 2
            if self.chars_left <= 0:
                return calls, {"call_session_id": session["id"], "after": after}
            lines, done, resume = self.read_call(session["id"], after)
            after = None  # a cursor belongs to the first call only
            calls.append(_call_summary(session, lines))
            if not done:
                return calls, {"call_session_id": session["id"], "after": resume}
        return calls, None


def _json_len(value: Any) -> int:
    """Length of value as the tool returns it."""
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _transcript_args_error(incident_id: Any, call_session_id: Any, after: Any) -> Optional[str]:
    """Why the arguments are refused, or None when they can be sent."""
    if not _is_api_id(incident_id):
        return _ERR_INVALID_ID
    if call_session_id is not None and not _is_api_id(call_session_id):
        return json.dumps({"error": "Invalid call_session_id"})
    if after is not None and not (call_session_id and _is_api_id(after)):
        return json.dumps({"error": "Invalid after: pass it with the call_session_id it came from"})
    return None


def _call_summary(session: Dict[str, Any], lines: list) -> Dict[str, Any]:
    return {
        "call_session_id": session.get("id"),
        "started_at": session.get("started_at"),
        "ended_at": session.get("ended_at"),  # null while the call is still going
        # One line per entry, so the result reads line by line when a person opens it.
        "transcript": lines,
    }


def _list_call_sessions(api_key: str, incident_id: str):
    """Every call of the incident, oldest first, as (sessions, error or None)."""
    listed: list = []
    after = None
    for _ in range(_CALL_SESSIONS_MAX_PAGES):
        params: Dict[str, Any] = {"incident_id": incident_id, "page_size": _TRANSCRIPT_PAGE_SIZE}
        if after:
            params["after"] = after
        page = _api_request(api_key, "GET", "/call_sessions", params=params)
        if "error" in page:
            return [], page
        listed.extend(page.get("call_sessions") or [])
        after = (page.get("pagination_meta") or {}).get("after")
        if not after:
            # The API lists newest first; a transcript reads in the order it happened.
            return [s for s in reversed(listed) if s.get("id")], None
    limit = _CALL_SESSIONS_MAX_PAGES * _TRANSCRIPT_PAGE_SIZE
    return [], {"error": f"This incident has more than {limit} calls, more than Aurora reads"}


def get_incidentio_call_transcript(
    incident_id: str,
    call_session_id: Optional[str] = None,
    after: Optional[str] = None,
    user_id: Optional[str] = None,
    **kwargs,
) -> str:
    """What responders said on the incident's Scribe calls, oldest call first."""
    if not user_id:
        return _ERR_NO_USER

    api_key = _get_incidentio_credentials(user_id)
    if not api_key:
        return _ERR_NOT_CONNECTED

    refused = _transcript_args_error(incident_id, call_session_id, after)
    if refused:
        return refused

    sessions, failed = _list_call_sessions(api_key, incident_id)
    if failed:
        return json.dumps(_transcript_error(failed))
    ids = [s["id"] for s in sessions]
    if call_session_id and call_session_id not in ids:
        return json.dumps({"error": "That call_session_id is not one of this incident's calls"})
    start = ids.index(call_session_id) if call_session_id else 0

    reader = _TranscriptReader(api_key)
    calls, following = reader.read_calls(sessions[start:], after)
    read_any = any(call["transcript"] for call in calls)
    if reader.error and not read_any:
        return json.dumps(_transcript_error(reader.error))

    # Notes and the cursor come before the calls: a person opening the result
    # reads from the top, and must see that it is partial before the transcript.
    result: Dict[str, Any] = {"incident_id": incident_id, "total_calls": len(sessions)}
    if reader.error:
        result["error"] = _transcript_error(reader.error)["error"]
    if following:
        result["note"] = _MORE_NOTE
        result["next"] = following
    elif not sessions:
        result["note"] = _NO_CALLS_NOTE
    elif not sessions[-1].get("ended_at"):
        result["note"] = _LIVE_NOTE
    elif not read_any:
        result["note"] = _EMPTY_CALLS_NOTE
    result["calls"] = calls
    # Unescaped, so a line in any script costs about its own length against the cap.
    return json.dumps(result, ensure_ascii=False, default=str)
