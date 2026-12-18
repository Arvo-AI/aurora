"""GCP configuration changes, read from the audit logs for the agent.

`gcp_config_changes` (the tool in `agent/tools/gcp_config_changes_tool.py`)
reads the newest Admin Activity and System Event audit entries of every project
the connected identity can see, or of one project or resource. There is no
fixed window: each project gives its newest changes, however old, and the agent
asks for older ones. A project that could not be read is named as unread: "no
changes found" and "could not look" are different answers, and only the first
lets an investigation rule a change out.

Asking the audit log through `gcloud logging read` works too, and is worse in
three ways this module exists for: a raw entry is far larger than the one line
it is cut to here, a read with no lower time limit takes longer than an
investigation can wait, and the raw entry names people.

Everything read here is written by whoever can act in the customer's projects
(resource names, principals), so it is cut, flattened to one line and presented
to the model as data. A person is never named: reports go out to chat and paging
tools, so a change made by a person says so and gives the domain only. Service
accounts are named in full.
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

logger = logging.getLogger(__name__)

# Every accessible project is read, newest entries first. What is bounded is
# the time one call takes and the rows it returns, not how many projects there
# are or how far back a change may be.
BUDGET_SECONDS = 20
REQUEST_TIMEOUT_SECONDS = 8
DEFAULT_ROWS = 40
MAX_ROWS = 100
# How far back each step of a read goes, in days. Not a limit on what is read:
# the last is the retention of Admin Activity logs, so it is the whole log.
REACH_BACK_DAYS = (1, 7, 30, 400)
MAX_PARALLEL_READS = 16
PROJECT_LIST_PAGE = 500

MAX_PROJECTS_NAMED = 30

_LOGGING_URL = "https://logging.googleapis.com/v2/entries:list"
_PROJECTS_URL = "https://cloudresourcemanager.googleapis.com/v1/projects"
_AUDIT_LOGS = ("cloudaudit.googleapis.com%2Factivity", "cloudaudit.googleapis.com%2Fsystem_event")

_HEADING = "RECENT CONFIGURATION CHANGES (GCP audit logs: Admin Activity and System Event)"
_ROW_PREFIX = "- "
_PEOPLE_NOTE = (
    "People are shown by their domain only. Who it was is in the audit log itself: Logs Explorer "
    "in the Google Cloud console, field protoPayload.authenticationInfo.principalEmail."
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f|]+")
_SPACES = re.compile(r"\s+")
# Bounded on both sides of the @, and a domain is labels then dots, so no
# part of the pattern can match the same text two ways.
_EMAIL = re.compile(r"(?:user:)?[A-Za-z0-9._%+-]{1,64}@((?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24})")
# What may go into a Logging filter from the agent: a resource or project name.
FILTER_TEXT = re.compile(r"^[A-Za-z0-9._/:@-]{1,200}$")


class AuditReadError(Exception):
    """One project's audit log could not be read; the message is safe to show."""


@dataclass(frozen=True)
class Change:
    """One configuration change, flattened for a prompt row."""

    time: str
    principal: str
    service: str
    method: str
    resource: str
    project: str
    hint: str = ""
    failed: str = ""


@dataclass
class AuditResult:
    until: datetime
    since: Optional[datetime] = None
    resource: str = ""
    searched: List[str] = field(default_factory=list)
    unreadable: Dict[str, str] = field(default_factory=dict)
    changes: List[Change] = field(default_factory=list)  # newest first
    read: int = 0  # how many changes were read, of which `changes` are the newest
    # Projects whose log was not read to its end, and the time the read got
    # back to: older changes there are unknown, not absent.
    reached: Dict[str, str] = field(default_factory=dict)
    error: str = ""  # nothing could be read at all, and why
    # The list of projects could not be read to its end: there may be projects
    # that were never searched.
    listing_incomplete: bool = False



# ---------------------------------------------------------------------------
# What to ask for
# ---------------------------------------------------------------------------

def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _second(stamp: str) -> str:
    """A log timestamp cut to the second: `2026-12-15T09:41:07.123456789Z` is
    nine digits nobody reads."""
    return stamp[:19] + "Z" if len(stamp) > 20 and stamp[19] == "." else stamp


def build_filter(until: datetime, since: Optional[datetime] = None, resource: str = "") -> str:
    """The Logging filter for configuration changes from *since* up to *until*.

    Admin Activity is every write to a resource's configuration; System Event
    is what Google's own systems did (a live migration, an autoscaler resize).
    Data Access logs are left out: they are reads, off by default, and huge.

    A GKE cluster's control plane writes to the same log constantly under
    `system:` principals, and leader-election leases alone would fill the page.
    """
    logs = " OR ".join(f'"{name}"' for name in _AUDIT_LOGS)
    # Up to the end of *until*'s second: rows show times to the second, so a
    # read that continues from the oldest time shown must not skip what else
    # happened in that second.
    parts = [f"logName:({logs})", f'timestamp<"{_rfc3339(until + timedelta(seconds=1))}"']
    if since is not None:
        parts.append(f'timestamp>="{_rfc3339(since)}"')
    if resource:
        # A change to something is not always logged against it: an IAM grant
        # to a service account is a change to the project's policy, and names
        # the account only as the member.
        parts.append(
            f'(protoPayload.resourceName:"{resource}"'
            f' OR protoPayload.serviceData.policyDelta.bindingDeltas.member:"{resource}"'
            f' OR protoPayload.request.name:"{resource}"'
            f' OR protoPayload.request.account_id:"{resource}")'
        )
    parts += [
        'NOT protoPayload.authenticationInfo.principalEmail:"system:"',
        'NOT protoPayload.methodName:"io.k8s.coordination.v1.leases"',
        # Polling a long-running operation is logged here too, and changes nothing.
        'NOT protoPayload.methodName:"Operations.GetOperation"',
    ]
    return " AND ".join(parts)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _failure_reason(response) -> str:
    status = ""
    try:
        status = str((response.json().get("error") or {}).get("status") or "")
    except ValueError:
        pass  # an error body that is not JSON: the status code alone names the failure
    if response.status_code == 403:
        return "permission denied (the connected identity needs roles/logging.viewer on the project)"
    if response.status_code == 404:
        return "project not found"
    return f"HTTP {response.status_code} {_clean(status, 40)}".strip()


def _entries_page(access_token: str, body: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    try:
        response = requests.post(
            _LOGGING_URL, headers={"Authorization": f"Bearer {access_token}"}, json=body, timeout=timeout,
        )
    except requests.Timeout as exc:
        raise AuditReadError("timed out") from exc
    except requests.RequestException as exc:
        raise AuditReadError(f"request failed ({type(exc).__name__})") from exc
    if response.status_code != 200:
        raise AuditReadError(_failure_reason(response))
    try:
        answer = response.json()
    except ValueError as exc:
        raise AuditReadError("unreadable response") from exc
    return answer if isinstance(answer, dict) else {}


def _floor(until: datetime, since: Optional[datetime]) -> datetime:
    return since if since is not None else until - timedelta(days=REACH_BACK_DAYS[-1])


def _steps_back(until: datetime, since: Optional[datetime]) -> List[Tuple[datetime, datetime]]:
    """The stretches of time to read, newest first: (from, to) pairs.

    Asked for everything up to a time, Google searches the whole retention
    period before it answers "nothing", which takes longer than an
    investigation can wait. So the read goes back in steps that grow: the
    last day answers at once, and a read that runs out of time can say how far
    back it got. The last step ends where Admin Activity retention does.
    """
    floor = _floor(until, since)
    steps: List[Tuple[datetime, datetime]] = []
    upper = until
    for days in REACH_BACK_DAYS:
        lower = max(until - timedelta(days=days), floor)
        if lower < upper:
            steps.append((lower, upper))
            upper = lower
    return steps


def _read_step(access_token: str, body: Dict[str, Any], deadline: float, rows: int,
               entries: List[dict], seen: set) -> bool:
    """Read one stretch of time into *entries*. True when all of it was read,
    False when the read had its *rows* or ran out of time first."""
    while True:
        answer = _entries_page(access_token, body, max(0.5, deadline - time.monotonic()))
        for entry in answer.get("entries") or []:
            # A step's end is the next one's start, so an entry on the
            # boundary comes back twice.
            if isinstance(entry, dict) and entry.get("insertId") not in seen:
                seen.add(entry.get("insertId") or object())
                entries.append(entry)
        token = answer.get("nextPageToken")
        if len(entries) >= rows or (token and time.monotonic() >= deadline):
            return False
        if not token:
            return True
        body = {**body, "pageToken": token}


def _list_entries(access_token: str, project: str, until: datetime, since: Optional[datetime],
                  resource: str, timeout: float, rows: int) -> Tuple[List[dict], Optional[str]]:
    """A project's newest audit entries, newest first, and how far back the read got.

    The second value is None when the log was read to its start (or to
    *since*). Otherwise it is the time the read reached, because it had its
    *rows* entries or *timeout* passed: older changes were not looked at.
    """
    deadline = time.monotonic() + timeout
    entries: List[dict] = []
    seen: set = set()
    floor = _floor(until, since)
    for lower, upper in _steps_back(until, since):
        body = {
            "resourceNames": [f"projects/{project}"],
            "filter": build_filter(upper, lower, resource),
            "orderBy": "timestamp desc",
            "pageSize": rows,
        }
        try:
            finished = _read_step(access_token, body, deadline, rows, entries, seen)
        except AuditReadError:
            if not entries and upper == until:
                raise  # nothing was read at all: the reason is the answer
            finished = False
        if not finished:
            del entries[rows:]
            return entries, _second(str(entries[-1].get("timestamp"))) if entries else _rfc3339(upper)
        if time.monotonic() >= deadline and lower > floor:
            return entries, _rfc3339(lower)
    return entries, None


def _accessible_projects(access_token: str, deadline: float) -> Tuple[List[str], bool]:
    """Every active project the identity can see, page after page, and whether
    that is all of them. What was listed before a failure or the deadline is
    kept: the root project is read in any case, so a failure here narrows the
    search and does not stop it."""
    found: List[str] = []
    params: Dict[str, Any] = {"filter": "lifecycleState:ACTIVE", "pageSize": PROJECT_LIST_PAGE}
    while time.monotonic() < deadline:
        try:
            response = requests.get(
                _PROJECTS_URL,
                headers={"Authorization": f"Bearer {access_token}"},
                params=params,
                timeout=min(REQUEST_TIMEOUT_SECONDS, max(0.5, deadline - time.monotonic())),
            )
            if response.status_code != 200:
                logger.info("[GcpChangeAudit] Project listing returned HTTP %s", response.status_code)
                break
            body = response.json()
        except (requests.RequestException, ValueError) as exc:
            logger.info("[GcpChangeAudit] Project listing failed (%s)", type(exc).__name__)
            break
        projects = body.get("projects") or []
        found.extend(p["projectId"] for p in projects if isinstance(p, dict) and p.get("projectId"))
        token = body.get("nextPageToken")
        if not token:
            return found, True
        params = {**params, "pageToken": token}
    return found, False


# ---------------------------------------------------------------------------
# One entry -> one row
# ---------------------------------------------------------------------------

def _clean(value: Any, limit: int) -> str:
    """One line of plain text, cut to *limit*. Keeps a value from the customer's
    log from breaking out of its row."""
    text = _SPACES.sub(" ", _CONTROL_CHARS.sub(" ", str(value if value is not None else ""))).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _dig(value: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _first_image(service: Any) -> Optional[str]:
    for path in (("spec", "template", "spec", "containers"), ("template", "containers")):
        containers = _dig(service, *path)
        if isinstance(containers, list) and containers and isinstance(containers[0], dict):
            return containers[0].get("image")
    return None


def _hint(payload: dict) -> str:
    """What the change set, where the entry says so.

    An audit entry always says who called what on which resource. Some also
    carry the request, and from those the value is worth a row of its own:
    "ingress=internal" answers a question the method name only raises.
    """
    request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
    # Cloud Run sends the Service as the request (v1) or under `service` (v2).
    service = request.get("service") if isinstance(request.get("service"), dict) else request
    hints: List[str] = []

    ingress = _dig(service, "metadata", "annotations", "run.googleapis.com/ingress") or service.get("ingress")
    if isinstance(ingress, str) and ingress:
        hints.append(f"ingress={ingress}")
    image = _first_image(service)
    if isinstance(image, str) and image:
        hints.append(f"image={image}")

    mask = request.get("updateMask")
    paths = mask.get("paths") if isinstance(mask, dict) else mask
    if isinstance(paths, list):
        paths = ",".join(str(path) for path in paths[:8])
    if isinstance(paths, str) and paths:
        hints.append(f"fields={paths}")

    hints.extend(_iam_hints(payload, request))
    return _shown("; ".join(hints), 240)


def _iam_hints(payload: dict, request: dict) -> List[str]:
    """Which account was created, and which roles were given to or taken from whom."""
    hints: List[str] = []
    account = request.get("account_id")
    if isinstance(account, str) and account:
        hints.append(f"account={account}")
    deltas = _dig(payload, "serviceData", "policyDelta", "bindingDeltas")
    shown = 0
    for delta in deltas if isinstance(deltas, list) else []:
        if isinstance(delta, dict) and shown < 3:
            shown += 1
            hints.append(f"{delta.get('action', '?')} {delta.get('role', '?')} {delta.get('member', '?')}")
    return hints


def normalise_entry(entry: dict, project: str) -> Optional[Change]:
    """An audit log entry as a Change, or None when it is not an audit record."""
    payload = entry.get("protoPayload")
    if not isinstance(payload, dict) or not payload.get("methodName"):
        return None
    status = payload.get("status") if isinstance(payload.get("status"), dict) else {}
    failed = ""
    if status.get("code"):
        failed = _shown(status.get("message") or f"code {status.get('code')}", 160)
    return Change(
        time=_second(_clean(entry.get("timestamp"), 32)),
        principal=_shown(_dig(payload, "authenticationInfo", "principalEmail") or "unknown", 120),
        service=_clean(payload.get("serviceName"), 60) or "-",
        method=_clean(payload.get("methodName"), 120),
        resource=_shown(payload.get("resourceName"), 200),
        project=_clean(project, 60),
        hint=_hint(payload),
        failed=failed,
    )


def _is_person(domain: str) -> bool:
    """Every service account and Google service agent has an address under
    gserviceaccount.com. Anything else is treated as a person's."""
    domain = domain.lower()
    return domain != "gserviceaccount.com" and not domain.endswith(".gserviceaccount.com")


def _without_people(text: str) -> str:
    """*text* with each person's address replaced by "a person at <domain>".
    Service accounts are not people and stay as they are."""
    def hide(match: "re.Match[str]") -> str:
        return match.group(0) if not _is_person(match.group(1)) else f"a person at {match.group(1)}"
    return _EMAIL.sub(hide, text)


def _shown(value: Any, limit: int) -> str:
    """A value from the log as a row shows it: people hidden first, then cut.
    Cut first, half an address could be left that no longer reads as one."""
    return _clean(_without_people(str(value if value is not None else "")), limit)


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------

def _read_projects(access_token: str, projects: List[str],
                   deadline: float, result: AuditResult, rows: int) -> None:
    """Read each project in parallel, filling *result*. A project still unread
    when the budget runs out is reported as timed out, not dropped."""
    raw: List[Change] = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_PARALLEL_READS)
    try:
        futures = {
            pool.submit(_list_entries, access_token, project, result.until, result.since,
                        result.resource, REQUEST_TIMEOUT_SECONDS, rows): project
            for project in projects
        }
        done, pending = concurrent.futures.wait(futures, timeout=max(0.0, deadline - time.monotonic()))
        for future in pending:
            future.cancel()
            result.unreadable[futures[future]] = "timed out"
        for future in done:
            project = futures[future]
            try:
                entries, reached = future.result()
            except AuditReadError as exc:
                result.unreadable[project] = str(exc)
                continue
            result.searched.append(project)
            if reached:
                result.reached[project] = reached
            raw.extend(c for c in (normalise_entry(entry, project) for entry in entries) if c)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    result.searched.sort(key=projects.index)
    raw.sort(key=lambda change: change.time, reverse=True)
    result.read = len(raw)
    result.changes = raw[:rows]


def fetch_config_changes(
    user_id: str,
    until: datetime,
    only_project: Optional[str] = None,
    since: Optional[datetime] = None,
    resource: str = "",
    rows: int = DEFAULT_ROWS,
) -> AuditResult:
    """Read the *rows* newest audit entries up to *until* with the org's read-only identity.

    Never raises: whatever goes wrong is in the result, because the agent has
    to be told that the logs could not be read.
    """
    result = AuditResult(until=until, since=since, resource=resource)
    deadline = time.monotonic() + BUDGET_SECONDS
    # An admin can limit a role to some projects. The token below belongs to
    # the connection, which sees them all, so the limit is applied here.
    from utils.auth.connector_access import access_for

    access = access_for(user_id)
    if only_project and not access.may_use("gcp", only_project):
        result.error = f"your role has no access to project {_clean(only_project, 60)}"
        return result
    try:
        from utils.auth.cloud_auth import generate_gcp_access_token

        token = generate_gcp_access_token(user_id, selected_project_id=only_project, mode="ask")
        access_token = token["access_token"]
    except Exception as exc:
        # The reason can come from google-auth; its type is enough for the log
        # and a fixed sentence is enough for the prompt.
        logger.warning("[GcpChangeAudit] No read-only GCP token (%s)", type(exc).__name__)
        result.error = "no read-only GCP credentials were available"
        return result

    accessible: List[str] = []
    if not only_project:
        # Half the budget at most: the rest is for reading what was listed.
        accessible, complete = _accessible_projects(
            access_token, min(deadline, time.monotonic() + BUDGET_SECONDS / 2),
        )
        result.listing_incomplete = not complete
    # The connection's own project first, then the rest by name: the same
    # question reads the same projects in the same order every time.
    wanted = [only_project] if only_project else [token.get("project_id"), *sorted(accessible)]
    projects = [p for p in dict.fromkeys(wanted) if p and access.may_use("gcp", p)]
    if not projects:
        result.error = (
            "the projects your role may read could not be listed" if result.listing_incomplete
            else "no GCP project is accessible to the connected identity and your role"
        )
        return result

    _read_projects(access_token, projects, deadline, result, rows)
    return result


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def _row(change: Change, name_project: bool = True) -> str:
    parts = [change.time, change.principal, change.service, change.method, change.resource or "-"]
    row = _ROW_PREFIX + " | ".join(parts)
    if change.hint:
        row += f" | {change.hint}"
    if name_project:
        row += f" [project {change.project}]"
    if change.failed:
        row += f" [FAILED: {change.failed}]"
    return row


def _listed(items: Sequence[str], joiner: str = ", ") -> str:
    """Items for a line of text; a long list is counted, not recited."""
    extra = len(items) - MAX_PROJECTS_NAMED
    return joiner.join(items[:MAX_PROJECTS_NAMED]) + (f"{joiner}and {extra} more" if extra > 0 else "")


def _not_reached(result: AuditResult) -> List[str]:
    """Where the read stopped short, said so that "none found" is never taken
    for "none exist": the project and the time its read got back to."""
    if not result.reached:
        return []
    stops = [f"{_clean(project, 60)} before {result.reached[project]}"
             for project in result.searched if project in result.reached]
    return [f"Not searched further back: {_listed(stops, '; ')}. Older changes there are unknown, not absent."]


def _scope(result: AuditResult) -> str:
    scope = f"Changes up to {_rfc3339(result.until)}"
    if result.since:
        scope += f", from {_rfc3339(result.since)}"
    if result.resource:
        scope += f", for changes that name '{_without_people(result.resource)}'"
    return scope + ", newest first."


def render_data(result: AuditResult) -> str:
    """The audit result as text: what was searched, then one row per change.

    This is what the tool returns and the report cites. It has three shapes and
    never mixes them up: rows, none found in the projects named, or could not
    read and why.
    """
    lines = [_HEADING, _scope(result)]
    if result.error:
        lines.append(f"Could not read the audit logs: {result.error}.")
        return "\n".join(lines)
    if result.searched:
        names = _listed([_clean(p, 60) for p in result.searched])
        lines.append(f"Projects searched ({len(result.searched)}): {names}.")
    if result.listing_incomplete:
        lines.append("The list of projects could not be read to its end: "
                     "projects not named here were not searched.")
    if result.unreadable:
        unread = [f"{_clean(project, 60)}: {reason}" for project, reason in sorted(result.unreadable.items())]
        lines.append(f"Could not read ({len(unread)}): {_listed(unread, '; ')}.")
    if not result.searched:
        return "\n".join(lines)
    if not result.changes:
        lines.append("No configuration changes found in the projects searched.")
        lines.extend(_not_reached(result))
        return "\n".join(lines)
    count = f"{result.read} change(s) read"
    if len(result.changes) < result.read:
        count += f"; the {len(result.changes)} newest are shown"
    count += f"; the oldest shown is from {result.changes[-1].time}"
    lines.append(count + ". Columns: time | who | service | method | resource | what changed.")
    lines.append(_PEOPLE_NOTE)
    # Before the rows: what keeps only the start of a long result keeps this.
    lines.extend(_not_reached(result))
    several = len(result.searched) > 1
    lines.extend(_row(change, name_project=several) for change in result.changes)
    return "\n".join(lines)
