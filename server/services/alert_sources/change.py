"""Change an alert where it lives: Datadog monitors and PagerDuty incidents.

Who may, and who said yes, is settled before (chat/backend/agent/tools/alert_tool.py). A refusal by the
platform is raised as Refused, in words a person can act on.
"""
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

MADE_BY = "Muted by Aurora"
# Datadog's own words for a state, at the front of an event's title: "[Triggered on {host:a}] name".
DATADOG_STATE = r"^\[(Triggered|Re-Triggered|Warn|Re-Warn|No Data|Re-No Data|Renotify|Recovered)"


class Refused(Exception):
    """The platform, or the key Aurora has for it, does not allow this."""


def _with_threshold(monitor: Dict[str, Any], value: float) -> Dict[str, Any]:
    """The monitor's query and options with a new critical threshold. Datadog keeps it in both."""
    options = dict(monitor.get("options") or {})
    found = re.fullmatch(r"(.*(?:<=|>=|<|>)\s*)(-?[\d.]+(?:e-?\d+)?)\s*", monitor.get("query") or "", re.DOTALL | re.IGNORECASE)
    thresholds = dict(options.get("thresholds") or {})
    if not found or value is None or "critical" not in thresholds or float(found[2]) != float(thresholds["critical"]):
        raise Refused("This Datadog monitor has no single threshold Aurora can change. Change it in Datadog.")
    return {"query": "%s%s" % (found[1], value), "options": {**options, "thresholds": {**thresholds, "critical": value}}}


class Datadog:
    """One Datadog monitor, read on creation. apply() does *op* to it, once the person said yes."""

    _NEEDS = {"mute": "monitors_downtime", "unmute": "monitors_downtime", "change": "monitors_write"}

    def __init__(self, user_id: str, monitor_id: str, op: str, account: str = ""):
        from routes.datadog.datadog_routes import _build_client_from_creds, list_datadog_accounts, select_datadog_account

        if op not in self._NEEDS or not re.fullmatch("[0-9]+", monitor_id):
            raise Refused("A Datadog alert, by its id, can be muted, unmuted or given a new threshold. Nothing else.")
        chosen = select_datadog_account(list_datadog_accounts(user_id), account)
        self._client = _build_client_from_creds(chosen) if chosen else None
        if not self._client:
            raise Refused("That Datadog account is not connected.")
        self.op, self._path = op, "/api/v1/monitor/%s" % monitor_id
        self.monitor = self._call("GET", self._path, "monitors_read")
        self.name = "the Datadog alert '%s'" % self.monitor.get("name")
        self.scope = "*"
        self._change: Dict[str, Any] = {}

    def _call(self, method: str, path: str, needs: str = "", **kwargs) -> Any:
        from routes.datadog.datadog_routes import DatadogAPIError

        try:
            response = self._client._request(method, path, **kwargs)
        except DatadogAPIError as exc:
            if getattr(getattr(exc.__cause__, "response", None), "status_code", None) == 403:
                raise Refused("Aurora's Datadog key needs the %s permission." % (needs or self._NEEDS[self.op])) from exc
            raise Refused("Datadog refused: %s" % str(exc)[:300]) from exc
        return response.json() if response.content else {}

    def only(self, service: str) -> None:
        """Keep the mute to this service: the monitor's other groups may be on services nothing else watches."""
        query = self.monitor.get("query") or ""
        if not self.monitor.get("multi") or re.findall(r"(!?)\bservice:([\w./*-]+)", query) == [("", service)]:
            return
        if not re.search(r"\bby\s*\{[^}]*\bservice\b", query):
            raise Refused("Left alone: it covers more than %s, and Datadog can't mute that part alone." % service)
        self.scope = "service:%s" % service

    def set_threshold(self, value: Optional[float]) -> str:
        self._change = _with_threshold(self.monitor, value)
        return "%s (now %s)" % (value, self.monitor["options"]["thresholds"]["critical"])

    def apply(self, until: Optional[datetime]) -> None:
        number = self._path.rsplit("/", 1)[1]
        if self.op == "change":
            now = self._call("GET", self._path, "monitors_read")
            if any(now.get(key) != self.monitor.get(key) for key in ("query", "options")):
                raise Refused("Someone changed it in Datadog meanwhile. Nothing was changed.")
            self._call("PUT", self._path, json=self._change)
            return
        others = False
        for match in self._call("GET", "/api/v2/monitor/%s/downtime_matches" % number).get("data") or []:
            held = self._call("GET", "/api/v2/downtime/%s" % match["id"])["data"]["attributes"]
            if held.get("message") == MADE_BY:
                self._call("DELETE", "/api/v2/downtime/%s" % match["id"])
            else:
                others = True
        if self.op == "mute":
            # An end always: without one Datadog mutes forever.
            self._call("POST", "/api/v2/downtime", json={"data": {"type": "downtime", "attributes": {
                "scope": self.scope, "monitor_identifier": {"monitor_id": int(number)}, "message": MADE_BY,
                "schedule": {"start": None, "end": until.isoformat()}}}})
        elif others:
            raise Refused("A mute someone set in Datadog still holds it. End that one in Datadog.")


class PagerDuty:
    """One PagerDuty incident, read on creation. apply() does *op* to it, once the person said yes."""

    def __init__(self, user_id: str, incident_id: str, op: str):
        from utils.notifications.pagerduty_notification_service import _credentials_client

        if not re.fullmatch(r"\w+", incident_id) or op not in ("ack", "close", "mute"):
            raise Refused("A PagerDuty incident, by its id, can be acknowledged, muted or closed. Nothing else.")
        self._client, creds = _credentials_client(user_id, incident_id)
        if not self._client:
            raise Refused("Aurora's PagerDuty key can't change incidents." if creds else "PagerDuty is not connected.")
        self.op, self._path = op, "/incidents/%s" % incident_id
        self.name = "the PagerDuty incident '%s'" % self._call("GET", self._path)["incident"].get("title")

    def _call(self, method: str, path: str, **kwargs) -> Any:
        from routes.pagerduty.pagerduty_helpers import PagerDutyAPIError

        try:
            return self._client._request(method, path, **kwargs).json()
        except PagerDutyAPIError as exc:
            raise Refused("PagerDuty refused: %s" % exc) from exc

    def apply(self, until: Optional[datetime]) -> None:
        status = "resolved" if self.op == "close" else "acknowledged"  # only an acknowledged incident can be snoozed
        self._call("PUT", self._path, json={"incident": {"type": "incident_reference", "status": status}})
        if self.op == "mute":
            seconds = int((until - datetime.now(timezone.utc)).total_seconds())
            try:
                self._call("POST", self._path + "/snooze", json={"duration": max(seconds, 60)})
            except Refused as exc:
                raise Refused("It is acknowledged, but not muted. %s" % exc) from exc
