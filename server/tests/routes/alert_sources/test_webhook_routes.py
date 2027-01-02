"""The three webhooks through Flask's test client.

These routes sit outside the RBAC decorators: the platform has no Aurora
session, so the secret or signature is the only gate. Each must refuse a
request before its body is parsed, and say the same thing whether the secret
is wrong or no connection exists.
"""

import base64
import hashlib
import hmac
import importlib
import json
import sys
from types import SimpleNamespace

import pytest

flask = pytest.importorskip("flask")

USER = "11111111-2222-3333-4444-555555555555"
OTHER_USER = "99999999-2222-3333-4444-555555555555"
SECRET = "s3cr3t-" + "x" * 30

GCP_BODY = {"version": "1.2", "incident": {"incident_id": "inc-1", "state": "open", "policy_name": "p"}}
ROOTLY_BODY = {"event": {"id": "evt-1", "type": "incident.created"}, "data": {"id": "inc-1", "title": "Checkout down"}}
VERCEL_BODY = {"id": "evt_1", "type": "alerts.triggered", "payload": {"projectId": "prj_1", "alerts": []}}
RAILWAY_BODY = {"type": "Deployment.crashed", "resource": {}, "timestamp": "2026-12-15T23:48:42.311Z"}


def _basic(password, user="aurora"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


def _signed(body: bytes, secret=SECRET):
    return {"x-vercel-signature": hmac.new(secret.encode(), body, hashlib.sha1).hexdigest(),
            "Content-Type": "application/json"}


def _rootly_signed(body: bytes, secret=SECRET, timestamp="1492774588"):
    signature = hmac.new(secret.encode(), timestamp.encode() + body, hashlib.sha256).hexdigest()
    return {"X-Rootly-Signature": f"t={timestamp},v1={signature}", "Content-Type": "application/json"}


def _credentials(provider, raw, secret=SECRET):
    """The headers with which *provider* proves it holds *secret*."""
    if provider == "gcpmonitoring":
        return _basic(secret)
    if provider == "railway":
        return {"Authorization": f"Bearer {secret}"}
    return (_rootly_signed if provider == "rootly" else _signed)(raw, secret)


SOURCES = {
    "gcpmonitoring": ("routes.gcpmonitoring.gcpmonitoring_routes", "gcpmonitoring_bp", "process_gcpmonitoring_alert"),
    "vercel": ("routes.vercel.vercel_routes", "vercel_bp", "process_vercel_event"),
    "railway": ("routes.railway.railway_routes", "railway_bp", "process_railway_event"),
    "rootly": ("routes.rootly.rootly_routes", "rootly_bp", "process_rootly_event"),
}


@pytest.fixture
def site(monkeypatch):
    """A Flask app with every blueprint, one connected user, and the queue recorded."""
    from services.alert_sources import connection

    application = flask.Flask(__name__)
    enqueued = []
    monkeypatch.setattr(connection, "stored",
                        lambda user_id, source: {"webhook_secret": SECRET} if user_id == USER else None)
    # The member who connected the source; the URL names that member here.
    monkeypatch.setattr(connection, "owner", lambda user_id, source: user_id)
    for provider, (module_name, blueprint, task) in SOURCES.items():
        # Other test modules reload Flask's globals or evict routes.*; import fresh
        # so the view reads the request the test client sets.
        module = (importlib.reload(sys.modules[module_name]) if module_name in sys.modules
                  else importlib.import_module(module_name))
        application.register_blueprint(getattr(module, blueprint), url_prefix=f"/{provider}")
        # The route's own name for the task is replaced: under the suite's Celery
        # stub the three tasks can be one object, so patching .delay would not do.
        monkeypatch.setattr(module, task, SimpleNamespace(
            delay=lambda payload, user_id=None, _p=provider: enqueued.append((_p, payload, user_id))))
    marked = []
    application.config["MARK_VERIFIED"] = connection.mark_verified
    monkeypatch.setattr(connection, "mark_verified",
                        lambda user_id, source, secret: marked.append((source.provider, user_id, secret)))
    rejected = []
    monkeypatch.setattr(connection, "note_rejected", lambda user_id, source: rejected.append((source.provider, user_id)))
    application.config["REJECTED"] = rejected
    application.config["ENQUEUED"] = enqueued
    application.config["MARKED"] = marked
    return application


def _enqueued(site):
    return site.config["ENQUEUED"]


# --- Google Cloud Monitoring: basic-auth password ---------------------------

def test_gcp_accepts_the_password_and_enqueues(site):
    resp = site.test_client().post(f"/gcpmonitoring/webhook/{USER}", json=GCP_BODY, headers=_basic(SECRET))

    assert resp.status_code == 200
    assert _enqueued(site) == [("gcpmonitoring", GCP_BODY, USER)]


@pytest.mark.parametrize("headers", [
    {}, _basic("wrong"), _basic(""), {"Authorization": f"Bearer {SECRET}"},
    {"X-Aurora-Webhook-Secret": SECRET},
])
def test_gcp_refuses_anything_but_the_password(site, headers):
    resp = site.test_client().post(f"/gcpmonitoring/webhook/{USER}", json=GCP_BODY, headers=headers)

    assert resp.status_code == 401
    assert _enqueued(site) == []


def test_gcp_token_in_the_url_is_not_a_credential(site):
    resp = site.test_client().post(f"/gcpmonitoring/webhook/{USER}?auth_token={SECRET}", json=GCP_BODY)
    assert resp.status_code == 401


# --- Vercel: signature over the raw body -------------------------------------

def test_vercel_accepts_a_signed_body_and_enqueues(site):
    body = json.dumps(VERCEL_BODY).encode()
    resp = site.test_client().post(f"/vercel/webhook/{USER}", data=body, headers=_signed(body))

    assert resp.status_code == 200
    assert _enqueued(site) == [("vercel", VERCEL_BODY, USER)]


def test_vercel_refuses_a_body_changed_after_signing(site):
    body = json.dumps(VERCEL_BODY).encode()
    tampered = body.replace(b"prj_1", b"prj_2")
    resp = site.test_client().post(f"/vercel/webhook/{USER}", data=tampered, headers=_signed(body))

    assert resp.status_code == 401
    assert _enqueued(site) == []


@pytest.mark.parametrize("headers", [
    {}, {"x-vercel-signature": ""}, {"x-vercel-signature": "0" * 40},
    {"Authorization": f"Bearer {SECRET}"},
])
def test_vercel_refuses_a_missing_or_wrong_signature(site, headers):
    body = json.dumps(VERCEL_BODY).encode()
    resp = site.test_client().post(f"/vercel/webhook/{USER}", data=body, headers=headers)
    assert resp.status_code == 401


def test_vercel_signature_under_another_secret_is_refused(site):
    body = json.dumps(VERCEL_BODY).encode()
    resp = site.test_client().post(f"/vercel/webhook/{USER}", data=body, headers=_signed(body, "other"))
    assert resp.status_code == 401


def test_vercel_signed_body_that_is_not_json_is_a_400(site):
    body = b"not json"
    resp = site.test_client().post(f"/vercel/webhook/{USER}", data=body, headers=_signed(body))
    assert resp.status_code == 400
    assert _enqueued(site) == []


# --- Railway: secret in a custom header ---------------------------------------

@pytest.mark.parametrize("headers", [
    {"Authorization": f"Bearer {SECRET}"}, {"X-Aurora-Webhook-Secret": SECRET},
])
def test_railway_accepts_the_secret_and_enqueues(site, headers):
    resp = site.test_client().post(f"/railway/webhook/{USER}", json=RAILWAY_BODY, headers=headers)

    assert resp.status_code == 200
    assert _enqueued(site) == [("railway", RAILWAY_BODY, USER)]


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"X-Aurora-Webhook-Secret": ""}])
def test_railway_refuses_a_missing_or_wrong_secret(site, headers):
    resp = site.test_client().post(f"/railway/webhook/{USER}", json=RAILWAY_BODY, headers=headers)

    assert resp.status_code == 401
    assert _enqueued(site) == []


# --- Rootly: signature over the timestamp and the raw body --------------------

def test_rootly_accepts_a_signed_body_and_enqueues(site):
    body = json.dumps(ROOTLY_BODY).encode()
    resp = site.test_client().post(f"/rootly/webhook/{USER}", data=body, headers=_rootly_signed(body))

    assert resp.status_code == 200
    assert _enqueued(site) == [("rootly", ROOTLY_BODY, USER)]


@pytest.mark.parametrize("event_type, private", [("incident.updated", False), ("incident.created", True)])
def test_rootly_event_nothing_will_come_of_is_accepted_and_not_queued(site, event_type, private):
    body = json.dumps({"event": {"id": "e", "type": event_type}, "data": {"id": "inc-1", "private": private}}).encode()
    resp = site.test_client().post(f"/rootly/webhook/{USER}", data=body, headers=_rootly_signed(body))

    assert resp.status_code == 200
    assert _enqueued(site) == []


def test_rootly_signature_covers_the_body_and_the_timestamp(site):
    body = json.dumps(ROOTLY_BODY).encode()
    headers = _rootly_signed(body)
    later = {**headers, "X-Rootly-Signature": headers["X-Rootly-Signature"].replace("t=1492774588", "t=1492774589")}

    for raw, sent in ((body.replace(b"inc-1", b"inc-2"), headers), (body, later)):
        assert site.test_client().post(f"/rootly/webhook/{USER}", data=raw, headers=sent).status_code == 401
    assert _enqueued(site) == []


def test_rootly_signature_parts_may_come_in_any_order_with_spaces(site):
    body = json.dumps(ROOTLY_BODY).encode()
    timestamp, signature = _rootly_signed(body)["X-Rootly-Signature"].split(",")
    resp = site.test_client().post(f"/rootly/webhook/{USER}", data=body,
                                   headers={"X-Rootly-Signature": f"{signature}, {timestamp}"})
    assert resp.status_code == 200


@pytest.mark.parametrize("header", [
    "", "t=1492774588", "v1=" + "0" * 64, "t=1492774588,v1=", "t=1492774588,v1=" + "0" * 64, "=,=", ",,,", "nonsense",
])
def test_rootly_refuses_a_malformed_or_wrong_signature(site, header):
    body = json.dumps(ROOTLY_BODY).encode()
    resp = site.test_client().post(f"/rootly/webhook/{USER}", data=body, headers={"X-Rootly-Signature": header})
    assert resp.status_code == 401


def test_rootly_refuses_a_signature_that_leaves_the_timestamp_out(site):
    """A bare HMAC of the body, with no timestamp to go with it, is not Rootly's scheme."""
    body = json.dumps(ROOTLY_BODY).encode()
    bare = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    for header in (f"v1={bare}", f"t=,v1={bare}"):
        resp = site.test_client().post(f"/rootly/webhook/{USER}", data=body, headers={"X-Rootly-Signature": header})
        assert resp.status_code == 401


# --- Every source -------------------------------------------------------------------------

def _valid_request(provider, body=None):
    """(raw body, headers) for a request the source accepts."""
    payload = {"gcpmonitoring": GCP_BODY, "vercel": VERCEL_BODY, "railway": RAILWAY_BODY,
               "rootly": ROOTLY_BODY}[provider] \
        if body is None else body
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    headers.update(_credentials(provider, raw))
    return raw, headers


@pytest.mark.parametrize("provider", SOURCES)
def test_a_user_with_no_connection_gets_the_same_answer_as_a_wrong_secret(site, provider):
    raw, headers = _valid_request(provider)
    not_connected = site.test_client().post(f"/{provider}/webhook/{OTHER_USER}", data=raw, headers=headers)
    wrong = site.test_client().post(f"/{provider}/webhook/{USER}", data=raw,
                                    headers={"Content-Type": "application/json"})

    assert not_connected.status_code == wrong.status_code == 401
    assert not_connected.get_json() == wrong.get_json()
    assert _enqueued(site) == []


@pytest.mark.parametrize("provider", SOURCES)
def test_an_unverified_request_is_refused_whatever_its_body(site, provider):
    """Verification comes first: a body that would be a 400 is still a 401."""
    resp = site.test_client().post(f"/{provider}/webhook/{USER}", data=b"\x00 not json",
                                   headers={"Content-Type": "application/json"})
    assert resp.status_code == 401


# --- the first request that passes the check is what connects the source -----

# What the notification channel's "Test connection" button sends. The task
# drops it, so the route is where it counts.
GCP_TEST_NOTIFICATION = {"version": "test", "incident": {
    "incident_id": "12345", "state": "open", "policy_name": "projects/12345/alertPolicies/12345",
    "condition_name": "Test condition", "summary": "Test Incident",
}}


@pytest.mark.parametrize("provider, body", [
    ("gcpmonitoring", None), ("gcpmonitoring", GCP_TEST_NOTIFICATION), ("vercel", None), ("railway", None), ("rootly", None),
    # Marked before the body is looked at: the platform proved it holds the secret.
    # Railway's "Test Webhook" sample is not documented, so nothing may depend on it.
    ("gcpmonitoring", b"not json"), ("vercel", b"not json"), ("railway", b"not json"), ("rootly", b"not json"),
    # An event Aurora has no use for still shows that the webhook works.
    ("rootly", {"event": {"id": "e", "type": "incident.updated"}, "data": {"id": "inc-1"}}),
])
def test_a_request_with_the_right_secret_marks_the_source_verified(site, provider, body):
    raw, headers = _valid_request(provider, body)
    site.test_client().post(f"/{provider}/webhook/{USER}", data=raw, headers=headers)

    assert site.config["MARKED"] == [(provider, USER, SECRET)]


@pytest.mark.parametrize("provider", SOURCES)
def test_a_request_with_the_wrong_secret_marks_nothing(site, provider):
    raw, _ = _valid_request(provider)
    wrong = _credentials(provider, raw, "wrong")
    for user, headers in ((USER, wrong), (USER, {}), (OTHER_USER, _valid_request(provider)[1])):
        resp = site.test_client().post(f"/{provider}/webhook/{user}", data=raw, headers=headers)
        assert resp.status_code == 401

    assert site.config["MARKED"] == []
    # Noted for the setup page, which says so while it waits.
    assert site.config["REJECTED"] == [(provider, USER), (provider, USER), (provider, OTHER_USER)]


@pytest.mark.parametrize("provider", SOURCES)
def test_an_alert_that_arrives_while_waiting_is_still_processed(site, provider, monkeypatch):
    """The first real alert is the one that connects Vercel; it must not be lost,
    and neither may any alert when the mark cannot be saved."""
    from services.alert_sources import connection

    attempts = []

    def down(*args):
        attempts.append(args)
        raise RuntimeError("database down")

    monkeypatch.setattr(connection, "mark_verified", site.config["MARK_VERIFIED"])
    monkeypatch.setattr(connection, "_verification", down)
    raw, headers = _valid_request(provider)

    resp = site.test_client().post(f"/{provider}/webhook/{USER}", data=raw, headers=headers)

    assert (resp.status_code, len(_enqueued(site)), len(attempts)) == (200, 1, 1)


@pytest.mark.parametrize("provider", SOURCES)
def test_malformed_user_id_is_refused(site, provider):
    raw, headers = _valid_request(provider)
    resp = site.test_client().post(f"/{provider}/webhook/not_a_valid.id", data=raw, headers=headers)
    assert resp.status_code == 400
    assert _enqueued(site) == []


@pytest.mark.parametrize("provider", SOURCES)
def test_oversized_body_is_refused(site, provider):
    from services.alert_sources.connection import MAX_BODY_BYTES

    raw, headers = _valid_request(provider, body=b'{"pad": "' + b"x" * MAX_BODY_BYTES + b'"}')
    resp = site.test_client().post(f"/{provider}/webhook/{USER}", data=raw, headers=headers)

    assert resp.status_code == 413
    assert _enqueued(site) == []


@pytest.mark.parametrize("provider", ["gcpmonitoring", "railway"])
def test_verified_body_that_is_not_a_json_object_is_a_400(site, provider):
    raw, headers = _valid_request(provider, body=[1, 2])
    resp = site.test_client().post(f"/{provider}/webhook/{USER}", data=raw, headers=headers)
    assert resp.status_code == 400


@pytest.mark.parametrize("provider", SOURCES)
def test_queue_failure_asks_the_platform_to_retry(site, provider, monkeypatch):
    module_name, _, task = SOURCES[provider]

    def broken(*args, **kwargs):
        raise RuntimeError("broker down")

    monkeypatch.setattr(sys.modules[module_name], task, SimpleNamespace(delay=broken))
    raw, headers = _valid_request(provider)
    resp = site.test_client().post(f"/{provider}/webhook/{USER}", data=raw, headers=headers)

    assert resp.status_code == 503


@pytest.mark.parametrize("provider", SOURCES)
def test_get_is_not_allowed(site, provider):
    assert site.test_client().get(f"/{provider}/webhook/{USER}").status_code == 405


@pytest.mark.parametrize("provider", SOURCES)
def test_an_unreadable_secret_store_asks_the_platform_to_retry(site, provider, monkeypatch):
    """Not a 401: that tells the platform the alert was refused for good."""
    from services.alert_sources import connection

    def down(user_id, source):
        raise connection.StoreUnavailable(source.provider)

    monkeypatch.setattr(connection, "stored", down)
    raw, headers = _valid_request(provider)
    resp = site.test_client().post(f"/{provider}/webhook/{USER}", data=raw, headers=headers)

    assert resp.status_code == 503
    assert _enqueued(site) == []


@pytest.mark.parametrize("provider", SOURCES)
def test_the_body_is_read_as_json_whatever_content_type_was_sent(site, provider):
    raw, headers = _valid_request(provider)
    headers["Content-Type"] = "text/plain"
    resp = site.test_client().post(f"/{provider}/webhook/{USER}", data=raw, headers=headers)

    assert resp.status_code == 200
    assert len(_enqueued(site)) == 1


@pytest.mark.parametrize("provider", SOURCES)
def test_a_body_no_database_would_store_is_a_400(site, provider):
    raw, headers = _valid_request(provider, body=b'{"type": "x", "value": NaN}')
    resp = site.test_client().post(f"/{provider}/webhook/{USER}", data=raw, headers=headers)

    assert resp.status_code == 400
    assert _enqueued(site) == []


ADMIN = "99999999-8888-7777-6666-555555555555"


def _good_request(provider):
    if provider == "gcpmonitoring":
        return {"json": GCP_BODY, "headers": _basic(SECRET)}
    if provider == "vercel":
        body = json.dumps(VERCEL_BODY).encode()
        return {"data": body, "headers": _signed(body)}
    if provider == "rootly":
        body = json.dumps(ROOTLY_BODY).encode()
        return {"data": body, "headers": _rootly_signed(body)}
    return {"json": {"type": "Deployment.crashed"}, "headers": {"Authorization": f"Bearer {SECRET}"}}


@pytest.mark.parametrize("provider", sorted(SOURCES))
def test_a_delivery_is_investigated_as_the_member_who_connected_the_source(site, provider, monkeypatch):
    # The secret is the org's, so a URL naming any member passes the check. An
    # editor who can read the secret must not get an investigation run as an admin.
    from services.alert_sources import connection

    monkeypatch.setattr(connection, "owner", lambda user_id, source: ADMIN)

    resp = site.test_client().post(f"/{provider}/webhook/{USER}", **_good_request(provider))

    assert resp.status_code == 200
    assert [user for _, _, user in _enqueued(site)] == [ADMIN]


@pytest.mark.parametrize("provider", sorted(SOURCES))
def test_an_unreadable_owner_asks_the_platform_to_retry(site, provider, monkeypatch):
    from services.alert_sources import connection

    def down(user_id, source):
        raise connection.StoreUnavailable(source.provider)

    monkeypatch.setattr(connection, "owner", down)

    resp = site.test_client().post(f"/{provider}/webhook/{USER}", **_good_request(provider))

    assert resp.status_code == 503
    assert _enqueued(site) == []


# --- who may hold the secret ---------------------------------------------------

@pytest.mark.parametrize("method, path", [
    ("POST", "/gcpmonitoring/connect"), ("GET", "/gcpmonitoring/webhook-url"),
    ("POST", "/gcpmonitoring/webhook-secret/rotate"),
    ("POST", "/railway/connect"), ("GET", "/railway/webhook-url"), ("POST", "/railway/webhook-secret/rotate"),
    ("POST", "/vercel/connect"), ("POST", "/rootly/connect"), ("DELETE", "/rootly/disconnect"),
    ("DELETE", "/gcpmonitoring/disconnect"), ("DELETE", "/railway/disconnect"), ("DELETE", "/vercel/disconnect"),
])
def test_only_an_admin_can_set_up_a_source_take_it_down_or_see_its_secret(site, monkeypatch, method, path):
    """Whoever holds the secret posts alerts investigated with the owner's access."""
    from utils.auth import rbac_decorators

    editor = {("connectors", "read"), ("connectors", "write")}
    monkeypatch.setattr(rbac_decorators, "get_user_id_from_request", lambda: USER)
    monkeypatch.setattr(rbac_decorators, "get_org_id_from_request", lambda: "org-a")
    monkeypatch.setattr(rbac_decorators, "enforce_with_reload", lambda u, o, r, a: (r, a) in editor)
    monkeypatch.setattr(rbac_decorators, "_audit_auth_failure", lambda *a, **k: None)

    resp = site.test_client().open(path, method=method, json={})

    assert resp.status_code == 403
    assert SECRET not in resp.get_data(as_text=True)
