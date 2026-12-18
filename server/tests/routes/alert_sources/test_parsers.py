"""What each platform's payload becomes.

The payload shapes are the ones the platforms document.
"""

from datetime import datetime, timezone

import pytest

from routes.gcpmonitoring import tasks as gcp
from routes.vercel import tasks as vercel
from services.alert_sources.ingest import STATE_CLOSED, STATE_INFO, STATE_OPEN


# ---------------------------------------------------------------------------
# Google Cloud Monitoring
# ---------------------------------------------------------------------------

def _gcp(state="open", **incident):
    body = {
        "incident_id": "0.opqiw61fsv7p",
        "scoping_project_id": "internal-project",
        "scoping_project_number": 12345,
        "url": "https://console.cloud.google.com/monitoring/alerting/incidents/0.opqiw61fsv7p?project=internal-project",
        "started_at": 1577840461,
        "ended_at": 1577877071 if state == "closed" else None,
        "state": state,
        "resource_name": "internal-project gke-cluster-1-default-pool-e2df4cbd-dgp3",
        "resource_display_name": "gke-cluster-1-default-pool-e2df4cbd-dgp3",
        "resource": {"type": "cloud_run_revision",
                     "labels": {"service_name": "checkout", "location": "us-central1"}},
        "policy_name": "Checkout 5xx",
        "condition_name": "5xx ratio above 5%",
        "severity": "Critical",
        "observed_value": "0.12",
        "threshold_value": "0.05",
        "summary": "5xx ratio for checkout is above the threshold of 0.05 with a value of 0.12.",
    }
    body.update(incident)
    return {"version": "1.2", "incident": body}


def test_gcp_open_incident():
    event = gcp.parse_event(_gcp())

    assert (event.source, event.state, event.external_id) == ("gcpmonitoring", STATE_OPEN, "0.opqiw61fsv7p")
    assert event.title == "Checkout 5xx: 5xx ratio above 5%"
    assert event.service == "checkout"
    assert event.severity == "critical"
    assert event.fired_at == datetime.fromtimestamp(1577840461, tz=timezone.utc)
    assert event.closed_at is None
    # The audit-log step reads this key to search one project instead of ten.
    assert event.metadata["gcp_project_id"] == "internal-project"
    assert event.metadata["resourceLabels"] == {"service_name": "checkout", "location": "us-central1"}


def test_gcp_close_names_the_same_incident_and_carries_its_end_time():
    opened, closed = gcp.parse_event(_gcp()), gcp.parse_event(_gcp(state="closed"))

    assert closed.state == STATE_CLOSED
    assert closed.external_id == opened.external_id
    assert closed.dedupe_key != opened.dedupe_key
    assert closed.closed_at == datetime.fromtimestamp(1577877071, tz=timezone.utc)


def test_gcp_retried_delivery_has_the_same_key():
    first, retried = gcp.parse_event(_gcp()), gcp.parse_event(_gcp())
    assert first.dedupe_key == retried.dedupe_key


def test_gcp_title_is_the_policy_and_condition_not_the_generated_subject():
    # Cloud Monitoring writes a subject itself when the policy sets none.
    generated = ("[ALERT - Critical] 4xx responses per minute > 5 on my-project Consumed API "
                 "labels {project_id=my-project, service=monitoring.googleapis.com}")
    assert gcp.parse_event(_gcp(documentation={"subject": generated})).title == "Checkout 5xx: 5xx ratio above 5%"


def test_gcp_subject_is_the_title_when_the_policy_has_no_name():
    event = gcp.parse_event(_gcp(policy_name="", condition_name="", documentation={"subject": "Checkout is failing"}))
    assert event.title == "Checkout is failing"


def test_gcp_service_label_names_the_service():
    # A Consumed API resource: no service_name, and its resource_name is the raw label list.
    event = gcp.parse_event(_gcp(
        resource={"type": "consumed_api", "labels": {"project_id": "my-project", "service": "monitoring.googleapis.com"}},
        resource_display_name="",
        resource_name="my-project Consumed API labels {project_id=my-project, service=monitoring.googleapis.com}",
    ))
    assert event.service == "monitoring.googleapis.com"


def test_gcp_service_falls_back_to_the_resource_name():
    event = gcp.parse_event(_gcp(resource={"type": "gce_instance", "labels": {"zone": "us-central1-a"}}))
    assert event.service == "gke-cluster-1-default-pool-e2df4cbd-dgp3"


@pytest.mark.parametrize("payload", [
    None, [], {}, {"incident": "x"},
    _gcp(incident_id=""),
    {**_gcp(), "version": "test"},  # the channel's "send test notification"
    _gcp(state="acknowledged"),
])
def test_gcp_ignores_what_is_not_an_incident_open_or_close(payload):
    assert gcp.parse_event(payload) is None


def test_gcp_bad_timestamps_do_not_raise():
    event = gcp.parse_event(_gcp(started_at="soon"))
    assert event is not None
    assert event.fired_at is None


# ---------------------------------------------------------------------------
# Vercel
# ---------------------------------------------------------------------------

def _vercel_alert(**body):
    payload = {
        "teamId": "team_1", "projectId": "prj_1", "projectSlug": "storefront", "teamSlug": "acme",
        "startedAt": 1765800000000, "severity": "high", "level": "project",
        "links": {"observability": "https://vercel.com/acme/storefront/observability/alerts/1"},
        "alerts": [{"alertId": "al_1", "title": "Error rate anomaly", "type": "anomaly",
                    "metric": "function_error_rate", "unit": "percent", "count": 12}],
    }
    payload.update(body)
    return {"id": "evt_1", "type": "alerts.triggered", "createdAt": 1765800001000, "payload": payload}


def test_vercel_alert_opens():
    event = vercel.parse_event(_vercel_alert())

    assert (event.source, event.state) == ("vercel", STATE_OPEN)
    assert event.title == "Error rate anomaly on storefront"
    assert event.service == "storefront"
    assert event.severity == "high"
    assert event.dedupe_key == "alert:al_1:1765800000000"
    assert event.fired_at == datetime.fromtimestamp(1765800000, tz=timezone.utc)
    assert event.metadata["incidentUrl"].startswith("https://vercel.com/")
    assert event.metadata["metrics"] == ["function_error_rate"]


def test_vercel_group_id_names_the_problem_when_present():
    assert vercel.parse_event(_vercel_alert(groupId="grp_9")).external_id == "grp_9"
    assert vercel.parse_event(_vercel_alert()).external_id == "prj_1:al_1:1765800000000"


def test_vercel_second_delivery_of_an_alert_is_the_same_delivery():
    # Sent again, under a new delivery id, when Vercel's own investigation finishes.
    fired = _vercel_alert(groupId="grp_9")
    investigated = {**_vercel_alert(groupId="grp_9"), "id": "evt_2", "createdAt": 1765800300000}

    assert vercel.parse_event(fired).dedupe_key == vercel.parse_event(investigated).dedupe_key == "alert:grp_9:al_1:1765800000000"


def test_vercel_a_later_alert_in_the_same_group_is_a_new_delivery():
    later = vercel.parse_event(_vercel_alert(groupId="grp_9", startedAt=1765803600000))
    assert later.dedupe_key != vercel.parse_event(_vercel_alert(groupId="grp_9")).dedupe_key


def test_vercel_alert_that_names_nothing_falls_back_to_the_delivery():
    event = vercel.parse_event(_vercel_alert(startedAt=None, alerts=[]))
    assert event.dedupe_key == "evt_1"


def test_vercel_several_alerts_in_one_event():
    extra = {"alertId": "al_2", "title": "Latency anomaly", "type": "anomaly", "metric": "p95"}
    body = _vercel_alert()
    body["payload"]["alerts"].append(extra)
    assert vercel.parse_event(body).title == "Error rate anomaly (+1 more) on storefront"


def test_vercel_unknown_severity_is_not_passed_through():
    assert vercel.parse_event(_vercel_alert(severity="<script>")).severity == "unknown"


def test_vercel_never_closes_an_incident():
    # Vercel has no "resolved" event; nothing it sends may be read as one.
    for event_type in ("alerts.triggered", "deployment.error"):
        body = _vercel_alert()
        body["type"] = event_type
        body["payload"]["deployment"] = {"id": "dpl_1", "name": "storefront"}
        assert vercel.parse_event(body).state != STATE_CLOSED


def test_vercel_failed_deployment_is_kept_and_opens_nothing():
    event = vercel.parse_event({
        "id": "evt_2", "type": "deployment.error", "createdAt": 1765800001000,
        "payload": {"deployment": {"id": "dpl_1", "name": "storefront"}, "project": {"id": "prj_1"}},
    })
    assert event.state == STATE_INFO
    assert event.external_id == "deployment:dpl_1"


@pytest.mark.parametrize("payload", [
    None, {}, {"type": "alerts.triggered"}, {"type": "alerts.triggered", "payload": "x"},
    {"id": "e", "type": "deployment.succeeded", "payload": {"deployment": {"id": "d"}}},
    {"id": "e", "type": "deployment.error", "payload": {}},
])
def test_vercel_ignores_other_events(payload):
    assert vercel.parse_event(payload) is None


def test_vercel_malformed_alert_list_does_not_raise():
    event = vercel.parse_event(_vercel_alert(alerts="nope", links=None))
    assert event.title == "Vercel alert on storefront"


# ---------------------------------------------------------------------------
# What a sender controls
# ---------------------------------------------------------------------------

def test_gcp_resource_labels_are_bounded():
    labels = {f"label_{n}": "v" * 5000 for n in range(500)}
    event = gcp.parse_event(_gcp(resource={"type": "gce_instance", "labels": labels}))

    kept = event.metadata["resourceLabels"]
    assert len(kept) == 20
    assert all(len(value) == 255 for value in kept.values())


def test_vercel_metrics_are_bounded_and_listed_once():
    alerts = [{"title": "t", "metric": f"m{n % 60}", "type": "anomaly"} for n in range(5000)]
    event = vercel.parse_event(_vercel_alert(alerts=alerts))

    assert len(event.metadata["metrics"]) == 50
    assert event.metadata["alertTypes"] == ["anomaly"]
