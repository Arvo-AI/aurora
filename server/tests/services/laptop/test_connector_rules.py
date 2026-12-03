"""The server's rules for gcloud, az and requests to a tool's own API.

The shared cases (test_readonly_vectors.py) hold the two copies together. These
are the properties the server relies on by itself: what a saved monitor may
hold, and which laptop a command is sent to.
"""

from datetime import datetime, timezone

import pytest

from services.laptop import apirules, cloudrules, readonly, routing
from services.laptop.store import Install


def _install(inventory, install_id="i1", user_id="u1", shared=False):
    return Install(id=install_id, org_id="o1", user_id=user_id, name="mac", inventory=inventory,
                   last_seen_at=datetime.now(timezone.utc), shared=shared)


INVENTORY = {"tools": [
    {"id": "gcloud", "runnable": True, "scope": {"projects": ["prod-1", "prod-2"]},
     "accounts": [{"kind": "account", "name": "me@corp.com", "project": "prod-1", "in_scope": True}]},
    {"id": "az", "runnable": True, "accounts": [
        {"kind": "subscription", "name": "Prod Sub", "id": "AAAA-1", "in_scope": True},
        {"kind": "subscription", "name": "Sandbox", "id": "bbbb-2", "in_scope": False}]},
    {"id": "api", "runnable": True, "accounts": [
        {"kind": "api", "name": "datadog", "label": "Datadog", "host": "api.datadoghq.com",
         "settings": {"site": "datadoghq.com"}, "login_from": ["the variable DD_API_KEY"], "in_scope": True},
        {"kind": "api", "name": "sentry", "label": "Sentry", "host": "sentry.io", "in_scope": False}]},
    {"id": "terraform", "runnable": False},
]}


def test_every_listed_request_is_a_read():
    assert len(apirules.APIS) >= 16
    for name, api in apirules.APIS.items():
        assert any(need.get("secret") for need in api["needs"].values()), name
        for read in api["reads"]:
            assert read["method"] in ("GET", "POST"), (name, read)
            if read["method"] == "POST":
                # A POST is a search whose body the rules know how to read.
                assert read.get("body") in ("json", "graphql-read", "spl"), (name, read)
            assert read["path"].startswith("/") and read["what"], (name, read)


@pytest.mark.parametrize("command", [
    "api datadog GET /api/v1/monitor",
    "api splunk POST /services/search/jobs/export --data '{\"search\": \"search index=main | stats count by host\"}'",
    "api newrelic POST /graphql --data '{\"query\": \"{ actor { user { name } } }\"}'",
    "gcloud run services list --region=us-central1",
    "gcloud logging read 'severity>=ERROR' --limit=10",
    "az vm list -g 'my group' --query '[].name'",
    "az monitor log-analytics query -w W --analytics-query 'AzureActivity | take 5'",
])
def test_a_read_may_be_sent_and_saved(command):
    assert readonly.rejection(command) == ""


@pytest.mark.parametrize("command", [
    "api datadog GET /api/v1/monitor | cat",
    "api datadog GET /api/v1/monitor; aws s3 ls",
    "api datadog GET /api/v1/monitor > out",
    "api splunk POST /services/search/jobs/export --data '{\"search\": \"search x | delete\"}'",
    "api datadog POST /api/v2/logs/events/search --data '{\"a\": NaN}'",
    "api datadog POST /api/v2/logs/events/search --data '[]'",
    "gcloud compute instances list && gcloud compute instances delete x",
    "gcloud compute instances delete list",
    "az vm list | sh",
    "az vm delete list",
    "glab api projects",
])
def test_anything_else_is_not(command):
    assert readonly.rejection(command) != ""


def test_a_splunk_search_is_read_command_by_command():
    assert apirules.spl_rejection('search "a | delete" | head 5') == ""
    assert apirules.spl_rejection("search a [ search b | fields host ]") == ""
    for search in ("search a | delete", "| rest /x", "search a [| outputlookup x]", "`m`", "", "search a |", 7):
        assert apirules.spl_rejection(search) != "", search


def test_a_gcloud_flag_cannot_take_the_next_word():
    assert cloudrules.gcloud_rejection(["compute", "instances", "list", "--zone", "delete"]) != ""
    assert cloudrules.gcloud_rejection(["--project=p", "compute", "instances", "list"]) != ""
    assert cloudrules.gcloud_project(["compute", "instances", "list", "--project=prod-2"]) == "prod-2"
    assert cloudrules.gcloud_project(["compute", "instances", "list"]) is None


def test_az_reads_a_shortened_flag_as_the_flag_it_is():
    assert "az reads it as --debug" in cloudrules.az_rejection(["vm", "list", "--de"])
    assert cloudrules.az_rejection(["vm", "list", "--subscript", "x"]) != ""
    assert cloudrules.az_rejection(["vm", "list", "--subscription", "x"]) == ""


def test_a_command_goes_to_a_laptop_that_has_the_login_it_names():
    install = _install(INVENTORY)
    serves = routing._serves
    named = routing._named_scope
    assert named(["api", "datadog", "GET", "/api/v1/monitor"]) == "datadog"
    assert serves(install, "api", "datadog")
    # Found on the laptop and left out of scope there.
    assert not serves(install, "api", "sentry")
    assert not serves(install, "api", "pagerduty")

    assert named(["gcloud", "compute", "instances", "list", "--project=prod-2"]) == "prod-2"
    assert named(["gcloud", "compute", "instances", "list"]) is None
    assert serves(install, "gcloud", "prod-2") and serves(install, "gcloud", None)
    assert not serves(install, "gcloud", "personal")

    assert named(["az", "vm", "list", "--subscription", "Prod Sub"]) == "Prod Sub"
    assert serves(install, "az", "Prod Sub") and serves(install, "az", "aaaa-1")
    assert not serves(install, "az", "Sandbox") and not serves(install, "az", "bbbb-2")
    assert not serves(install, "aws", None)


def test_the_agent_is_told_which_requests_a_laptop_makes(monkeypatch):
    from chat.backend.agent.tools import laptop_tool

    described = laptop_tool._describe(_install(INVENTORY), {"i1"})
    assert [p["program"] for p in described["programs"]] == ["az", "gcloud"]
    assert described["programs"][1]["limits"] == {"projects": ["prod-1", "prod-2"]}
    assert [a["tool"] for a in described["apis"]] == ["datadog"]
    datadog = described["apis"][0]
    assert datadog["settings"] == {"site": "datadoghq.com"}
    assert any(line.startswith("GET /api/v1/monitor: ") for line in datadog["requests"])
    assert any(line.startswith("POST /api/v2/logs/events/search --data JSON: ") for line in datadog["requests"])
    # Where the login is on the laptop is the engineer's business, not the agent's.
    assert "login_from" not in str(described)
    assert described["found_but_not_run"] == ["terraform"]
