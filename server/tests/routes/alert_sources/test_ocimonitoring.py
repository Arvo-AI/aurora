"""Oracle Cloud Monitoring: the delivered messages, the confirmation link, and the webhook.

The messages are deliveries captured from a real tenancy, with the OCIDs,
names and the creator's address replaced.
"""

import base64
import copy
import importlib
import json
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from routes.ocimonitoring import tasks as oci
from services.alert_sources.ingest import STATE_CLOSED, STATE_INFO, STATE_OPEN

flask = pytest.importorskip("flask")

ALARM_OCID = "ocid1.alarm.oc1.ca-toronto-1.amaaaaaaexample"
SUBSCRIPTION = "ocid1.onssubscription.oc1.ca-toronto-1.aaaaaaaaexample"
CONFIRM_URL = (f"https://cell1.notification.ca-toronto-1.oci.oraclecloud.com/20181201/subscriptions/"
               f"{SUBSCRIPTION}/confirmation?token=dG9rZW4=&protocol=CUSTOM_HTTPS")

ALARM = {
    "dedupeKey": "628b8c09-4c93-474b-8048-f73809987fcf",
    "title": "Queue depth high",
    "body": "Queue depth on payments is above 5.",
    "type": "OK_TO_FIRING",
    "severity": "CRITICAL",
    "timestampEpochMillis": 1797635100000,
    "timestamp": "2026-12-18T23:05:00Z",
    "alarmMetaData": [{
        "id": ALARM_OCID,
        "status": "FIRING",
        "severity": "CRITICAL",
        "namespace": "example_app",
        "query": "queue_depth[1m].max() > 5",
        "totalMetricsFiring": 1,
        "dimensions": [{"service": "payments"}],
        "alarmUrl": f"https://cloud.oracle.com/monitoring/alarms/{ALARM_OCID}?region=ca-toronto-1",
        "alarmSummary": "Alarm \"Queue depth high\" is in a \"FIRING\" state; because 1 metric meets the "
                        "trigger rule: \"queue_depth[1m].max() > 5\", with a trigger delay of 1 minute",
        "metricValues": [{"queue_depth[1m].max()": "10.00"}],
        "alarmLabels": [],
        "pendingDuration": {"seconds": 60, "nanos": 0},
    }],
    "notificationType": "Grouped messages across metric streams",
    "isStreamNotification": False,
    "version": 1.7,
}

EVENT = {
    "eventType": "com.oraclecloud.objectstorage.createbucket",
    "cloudEventsVersion": "0.1",
    "eventTypeVersion": "2.0",
    "source": "ObjectStorage",
    "eventTime": "2026-12-18T23:05:01Z",
    "contentType": "application/json",
    "data": {
        "compartmentId": "ocid1.compartment.oc1..aaaaaaaaexample",
        "compartmentName": "example-compartment",
        "resourceName": "example-bucket",
        "resourceId": "/n/examplens/b",
        "availabilityDomain": "YYZ-AD-1",
        "freeformTags": {},
        "definedTags": {"Oracle-Tags": {"CreatedBy": "default/admin@example.com"}},
        "additionalDetails": {"bucketName": "example-bucket", "namespace": "examplens"},
    },
    "eventID": "62721026-f715-eeeb-9b27-7ded5c8ac900",
    "extensions": {"compartmentId": "ocid1.compartment.oc1..aaaaaaaaexample"},
}


def _alarm(kind="OK_TO_FIRING", **top):
    payload = copy.deepcopy(ALARM)
    payload["type"] = kind
    payload.update(top)
    return payload


def _event(event_type=EVENT["eventType"], **data):
    payload = copy.deepcopy(EVENT)
    payload["eventType"] = event_type
    payload["data"].update(data)
    return payload


# --- alarms ----------------------------------------------------------------

def test_a_firing_alarm_opens_an_incident():
    event = oci.parse_delivery(_alarm())

    assert (event.source, event.state, event.external_id) == ("ocimonitoring", STATE_OPEN, ALARM["dedupeKey"])
    assert event.title == "Queue depth high"
    assert event.service == "payments"
    assert event.severity == "critical"
    assert event.fired_at == datetime(2026, 12, 18, 23, 5, tzinfo=timezone.utc)
    assert event.metadata["query"] == "queue_depth[1m].max() > 5"
    assert event.metadata["namespace"] == "example_app"
    assert event.metadata["metricValues"] == [{"queue_depth[1m].max()": "10.00"}]
    assert event.metadata["alarmUrl"].startswith("https://cloud.oracle.com/monitoring/alarms/")


def test_a_repeat_opens_nothing():
    assert oci.parse_delivery(_alarm("REPEAT", timestamp="2026-12-18T23:06:00Z")) is None


def test_a_retried_delivery_has_the_same_key():
    assert oci.parse_delivery(_alarm()).dedupe_key == oci.parse_delivery(_alarm()).dedupe_key


def test_the_next_episode_of_the_same_alarm_is_a_new_problem_start_and_end():
    """Oracle keeps the dedupeKey from one episode to the next; seen in a real tenancy."""
    later = {"timestampEpochMillis": 1797635700000, "timestamp": "2026-12-18T23:15:00Z"}
    first_open, first_close = oci.parse_delivery(_alarm()), oci.parse_delivery(_alarm("FIRING_TO_OK"))
    second_open = oci.parse_delivery(_alarm(**later))
    second_close = oci.parse_delivery(_alarm("FIRING_TO_OK", **later))

    assert first_open.external_id == second_open.external_id == second_close.external_id
    assert len({first_open.dedupe_key, first_close.dedupe_key, second_open.dedupe_key, second_close.dedupe_key}) == 4


@pytest.mark.parametrize("kind", ["FIRING_TO_OK", "RESET"])
def test_back_to_ok_or_reset_closes_the_same_incident(kind):
    opened, closed = oci.parse_delivery(_alarm()), oci.parse_delivery(_alarm(kind))

    assert closed.state == STATE_CLOSED
    assert closed.external_id == opened.external_id
    assert closed.dedupe_key != opened.dedupe_key
    assert closed.closed_at is not None and closed.fired_at is None


def test_an_alarm_on_a_resource_is_named_by_the_resource():
    payload = _alarm()
    payload["alarmMetaData"][0]["dimensions"] = [{"resourceId": "ocid1.instance.x", "resourceDisplayName": "db-1"}]
    assert oci.parse_delivery(payload).service == "db-1"


def test_an_alarm_with_no_dimension_is_named_by_its_title():
    payload = _alarm()
    payload["alarmMetaData"][0]["dimensions"] = []
    assert oci.parse_delivery(payload).service == "Queue depth high"


@pytest.mark.parametrize("payload", [
    _alarm("SOMETHING_NEW"), _alarm(dedupeKey=""), _alarm(dedupeKey=None),
    {"ConfirmationURL": CONFIRM_URL}, {"hello": "world"}, [], "text", None,
])
def test_anything_else_is_ignored(payload):
    assert oci.parse_delivery(payload) is None


def test_malformed_alarm_fields_do_not_raise():
    payload = _alarm(timestampEpochMillis="soon", timestamp="later", severity=["x"], alarmMetaData="none")
    event = oci.parse_delivery(payload)
    assert event.state == STATE_OPEN and event.severity == "unknown" and event.fired_at is None


def test_metric_values_are_bounded():
    payload = _alarm()
    payload["alarmMetaData"][0]["metricValues"] = [{f"m{i}": "1"} for i in range(100)]
    assert len(oci.parse_delivery(payload).metadata["metricValues"]) == 20


# --- events ----------------------------------------------------------------

def test_an_event_opens_an_incident_about_its_resource():
    event = oci.parse_delivery(_event())

    assert (event.state, event.external_id, event.dedupe_key) == (STATE_OPEN, EVENT["eventID"], EVENT["eventID"])
    assert event.title == "objectstorage.createbucket: example-bucket"
    assert event.service == "example-bucket"
    assert event.metadata["compartmentName"] == "example-compartment"
    assert event.fired_at == datetime(2026, 12, 18, 23, 5, 1, tzinfo=timezone.utc)


def test_an_event_with_a_name_is_titled_by_it():
    event = oci.parse_delivery(_event(
        "com.oraclecloud.databaseservice.autonomous.database.critical",
        resourceName="atp-prod", additionalDetails={"eventName": "AutonomousDatabaseDown"}))
    assert event.title == "AutonomousDatabaseDown: atp-prod"
    assert event.severity == "critical"


def test_an_information_event_opens_nothing():
    event = oci.parse_delivery(_event("com.oraclecloud.databaseservice.autonomous.database.information"))
    assert event.state == STATE_INFO
    assert event.severity == "low"


def test_an_event_without_data_or_id_is_ignored():
    assert oci.parse_delivery({**EVENT, "data": None}) is None
    assert oci.parse_delivery({**EVENT, "eventID": ""}) is None


# --- the confirmation link -------------------------------------------------

def test_the_confirmation_link_of_oracle_notifications_is_opened():
    assert oci.confirmation_target(CONFIRM_URL) == CONFIRM_URL


@pytest.mark.parametrize("url", [
    CONFIRM_URL.replace("https://", "http://"),
    CONFIRM_URL.replace("oraclecloud.com", "oraclecloud.com.evil.example"),
    CONFIRM_URL.replace("cell1.notification", "cell1.notification.evil"),
    CONFIRM_URL.replace("https://", "https://user:pw@"),
    CONFIRM_URL.replace(".com/", ".com:8443/"),
    CONFIRM_URL.replace("/confirmation", "/unsubscription"),
    CONFIRM_URL.replace("/20181201/", "/20181201/../"),
    "https://example.com/confirmation", "", None, 42,
    CONFIRM_URL + "x" * 2000,
])
def test_any_other_link_is_not_opened(url):
    assert oci.confirmation_target(url) is None


def test_confirming_opens_the_link_once_without_following_redirects(monkeypatch):
    requests = pytest.importorskip("requests")
    calls = []
    monkeypatch.setattr(requests, "get", lambda url, **kw: calls.append((url, kw)) or SimpleNamespace(status_code=200))

    assert oci.open_confirmation(CONFIRM_URL) == 200
    assert calls == [(CONFIRM_URL, {"timeout": 10, "allow_redirects": False})]


def test_confirming_a_foreign_link_opens_nothing(monkeypatch):
    requests = pytest.importorskip("requests")
    calls = []
    monkeypatch.setattr(requests, "get", lambda *a, **kw: calls.append(a))

    assert oci.open_confirmation("https://example.com/x") is None
    assert calls == []


# --- the webhook -----------------------------------------------------------

USER = "11111111-2222-3333-4444-555555555555"
OTHER_USER = "99999999-2222-3333-4444-555555555555"
SECRET = "s3cr3t-" + "x" * 30
MODULE = "routes.ocimonitoring.ocimonitoring_routes"


def _basic(password, user="aurora"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


@pytest.fixture
def site(monkeypatch):
    from services.alert_sources import connection

    module = importlib.reload(sys.modules[MODULE]) if MODULE in sys.modules else importlib.import_module(MODULE)
    application = flask.Flask(__name__)
    application.register_blueprint(module.ocimonitoring_bp, url_prefix="/ocimonitoring")
    seen = {"alerts": [], "confirmations": [], "marked": [], "rejected": []}
    monkeypatch.setattr(connection, "stored",
                        lambda user_id, source: {"webhook_secret": SECRET} if user_id == USER else None)
    monkeypatch.setattr(connection, "owner", lambda user_id, source: user_id)
    monkeypatch.setattr(connection, "mark_verified", lambda user_id, source, secret: seen["marked"].append(user_id))
    monkeypatch.setattr(connection, "note_rejected", lambda user_id, source: seen["rejected"].append(user_id))
    monkeypatch.setattr(module, "process_ocimonitoring_alert", SimpleNamespace(
        delay=lambda payload, user_id=None: seen["alerts"].append((payload, user_id))))
    monkeypatch.setattr(module, "confirm_subscription", SimpleNamespace(
        delay=lambda url: seen["confirmations"].append(url)))
    application.config["SEEN"] = seen
    return application


def _post(site, body, headers=None, user=USER):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return site.test_client().post(f"/ocimonitoring/webhook/{user}", data=raw,
                                   headers={"Content-Type": "application/json", **(headers or {})})


def test_a_request_without_credentials_is_challenged_and_not_counted_as_refused(site):
    """Oracle sends the password only after a 401 that asks for basic auth."""
    resp = _post(site, ALARM)

    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"].startswith("Basic ")
    assert site.config["SEEN"]["rejected"] == [] and site.config["SEEN"]["alerts"] == []


@pytest.mark.parametrize("headers", [_basic("wrong"), _basic(""),
                                     {"Authorization": f"Bearer {SECRET}"}])
def test_wrong_credentials_are_refused_and_challenged(site, headers):
    resp = _post(site, ALARM, headers)

    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"].startswith("Basic ")
    assert site.config["SEEN"]["alerts"] == []


def test_a_user_with_no_connection_gets_the_same_answer_as_a_wrong_password(site):
    not_connected = _post(site, ALARM, _basic(SECRET), user=OTHER_USER)
    wrong = _post(site, ALARM, _basic("wrong"))
    assert not_connected.status_code == wrong.status_code == 401
    assert not_connected.get_json() == wrong.get_json()


def test_an_alarm_with_the_password_is_enqueued(site):
    resp = _post(site, ALARM, _basic(SECRET))

    assert resp.status_code == 200
    assert site.config["SEEN"]["alerts"] == [(ALARM, USER)]
    assert site.config["SEEN"]["marked"] == [USER]


def test_a_confirmation_request_is_confirmed_not_ingested(site):
    resp = _post(site, {"ConfirmationURL": CONFIRM_URL},
                 {**_basic(SECRET), "X-OCI-NS-MessageType": "SubscriptionConfirmation",
                  "X-OCI-NS-ConfirmationURL": CONFIRM_URL})

    assert resp.status_code == 200
    assert site.config["SEEN"]["confirmations"] == [CONFIRM_URL]
    assert site.config["SEEN"]["alerts"] == []


def test_a_body_that_is_not_json_is_a_400_after_the_password(site):
    assert _post(site, b"not json", _basic(SECRET)).status_code == 400
    assert _post(site, b"not json").status_code == 401


def test_the_subscription_url_carries_the_password():
    module = importlib.import_module(MODULE)
    url = module.subscription_url(f"https://aurora.example.com/ocimonitoring/webhook/{USER}", "p@ss/word")
    assert url == f"https://aurora:p%40ss%2Fword@aurora.example.com/ocimonitoring/webhook/{USER}"
