"""Issue and resolve revocable alert URLs tied to the connector's database row."""
import base64
import binascii
from functools import wraps
import hashlib
import hmac
import json
import re
import secrets
import time

from flask import abort, g, make_response, request

from utils.auth.stateless_auth import get_org_id_from_request, set_rls_context
from utils.db.connection_pool import db_pool

_SIGNED = {"grafana", "jira", "pagerduty", "incidentio", "spinnaker"}
_CONFIGURED_BY_SENDER = {"pagerduty", "incidentio"}
_TOKEN = re.compile(r"wh1_[A-Za-z0-9_-]{43}\Z")


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _store():
    from utils.secrets.secret_ref_utils import secret_manager
    return secret_manager


def connection_scopes(provider, user_id):
    if provider == "datadog":
        from routes.datadog.datadog_routes import account_label, list_datadog_accounts
        return [account_label(account) for account in list_datadog_accounts(user_id)]
    if provider == "splunk":
        from utils.splunk_accounts import account_allowed, list_splunk_accounts
        return [a["account_id"] for a in list_splunk_accounts(user_id, raise_on_error=True)
                if account_allowed(user_id, a["account_id"])]
    return [""]


def revoke_account_route(provider, scope):
    org = get_org_id_from_request()
    if not org:
        abort(403)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT set_config('myapp.current_org_id', %s, true)", (org,))
        cur.execute("DELETE FROM alert_webhook_bindings WHERE org_id=%s AND provider=%s AND scope=%s",
                    (org, provider, scope))
        conn.commit()


def provision(provider, user_id, *, scope="", sender_secret=None):
    org = get_org_id_from_request()
    if not org:
        abort(403)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        set_rls_context(cur, conn, user_id, org_id=org)
        if provider == "grafana":
            # Grafana is a webhook-only connection. An authenticated editor can prepare it.
            cur.execute("INSERT INTO user_tokens (user_id, org_id, provider, is_active) "
                        "VALUES (%s,%s,'grafana',FALSE) ON CONFLICT (org_id, provider) DO NOTHING",
                        (user_id, org))
        cur.execute("SELECT id, is_active FROM user_tokens WHERE org_id=%s AND provider=%s FOR UPDATE",
                    (org, provider))
        connection = cur.fetchone()
        if not connection or (not connection[1] and provider != "grafana"):
            abort(409, "Connect this integration before configuring its webhook")
        connection_id = connection[0]
        cur.execute("SELECT secret_ref FROM alert_webhook_bindings WHERE connection_id=%s AND scope=%s", (connection_id, scope))
        row = cur.fetchone()
        store = _store()
        name = f"aurora-alert-hook-{provider}-{connection_id}-{hashlib.sha256(scope.encode()).hexdigest()[:24]}"
        if row:
            config = json.loads(store.get_secret(row[0]))
        else:
            config = {"token": "wh1_" + secrets.token_urlsafe(32)}
            if provider in _SIGNED - _CONFIGURED_BY_SENDER:
                config["signing_key"] = secrets.token_urlsafe(32)
        if sender_secret is not None:
            config["signing_key"] = sender_secret
        if not row or sender_secret is not None:
            ref = store.store_secret(name, json.dumps(config))
            cur.execute("INSERT INTO alert_webhook_bindings (connection_id, org_id, owner_id, provider, scope, token_digest, secret_ref) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (connection_id, scope) DO UPDATE SET secret_ref=EXCLUDED.secret_ref",
                        (connection_id, org, user_id, provider, scope, _digest(config["token"]), ref))
        conn.commit()
        return config


def setup_alert_webhook(provider):
    def decorate(fn):
        @wraps(fn)
        def wrapped(user_id, *args, **kwargs):
            scopes = connection_scopes(provider, user_id)
            if not scopes:
                abort(409, "Connect an account before configuring webhook delivery")
            configs = {scope: provision(provider, user_id, scope=scope) for scope in scopes}
            g.alert_webhook_accounts = {scope: c["token"] for scope, c in configs.items() if scope}
            config = configs[scopes[0]]
            g.alert_webhook_token = config["token"]
            g.alert_delivery_key = config.get("signing_key", "")
            response = make_response(fn(user_id, *args, **kwargs))
            response.headers["Cache-Control"] = "private, no-store"
            return response
        return wrapped
    return decorate


def _same(expected, received):
    return isinstance(received, str) and hmac.compare_digest(expected.encode(), received.encode())


def valid_delivery(provider, headers, raw, key):
    if provider not in _SIGNED:
        return True
    if not key:
        return False
    if provider == "incidentio":
        msg_id = headers.get("webhook-id") or headers.get("svix-id", "")
        stamp = headers.get("webhook-timestamp") or headers.get("svix-timestamp", "")
        candidates = headers.get("webhook-signature") or headers.get("svix-signature", "")
        try:
            if not msg_id or abs(time.time() - int(stamp)) > 300:
                return False
            secret = base64.b64decode(key[6:], validate=True) if key.startswith("whsec_") else key.encode()
            signed = msg_id.encode() + b"." + stamp.encode() + b"." + raw
            expected = "v1," + base64.b64encode(hmac.digest(secret, signed, "sha256")).decode()
            return any(_same(expected, s) for s in candidates.split())
        except (ValueError, binascii.Error):
            return False
    if provider == "grafana" and (stamp := headers.get("X-Grafana-Alerting-Timestamp")):
        if not stamp.isascii() or not stamp.isdigit() or len(stamp) > 12 or abs(time.time() - int(stamp)) > 300:
            return False
        raw = stamp.encode() + b":" + raw
    expected = hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    if provider == "grafana":
        return _same(expected, headers.get("X-Grafana-Alerting-Signature"))
    if provider == "jira":
        return _same("sha256=" + expected, headers.get("X-Hub-Signature"))
    if provider == "pagerduty":
        return any(_same("v1=" + expected, item.strip())
                   for item in headers.get("X-PagerDuty-Signature", "").split(","))
    # Native Echo supports custom headers. A signing relay may send Aurora's HMAC instead.
    if "X-Aurora-Signature" in headers:
        return _same(expected, headers.get("X-Aurora-Signature"))
    return _same("Bearer " + key, headers.get("Authorization"))


def verify_connection(provider, token):
    if not _TOKEN.fullmatch(token):
        abort(404)
    digest = _digest(token)
    with db_pool.get_admin_connection() as conn, conn.cursor() as cur:
        # Only this hash-indexed lookup precedes tenant context. No bearer values live in this table.
        cur.execute("SELECT set_config('myapp.alert_webhook_digest', %s, true)", (digest,))
        cur.execute("SELECT owner_id, org_id, connection_id, scope FROM alert_webhook_bindings "
                    "WHERE provider=%s AND token_digest=%s", (provider, digest))
        binding = cur.fetchone()
        if not binding:
            abort(404)
        owner, org, connection_id, scope = binding
        set_rls_context(cur, conn, owner, org_id=org)
        cur.execute("SELECT t.is_active, b.secret_ref, t.user_id FROM alert_webhook_bindings b "
                    "JOIN user_tokens t ON t.id=b.connection_id AND t.org_id=b.org_id AND t.provider=b.provider "
                    "JOIN users u ON u.id=t.user_id AND u.org_id=t.org_id "
                    "WHERE t.id=%s AND b.provider=%s AND b.token_digest=%s FOR UPDATE OF t",
                    (connection_id, provider, digest))
        row = cur.fetchone()
        if not row or (not row[0] and provider != "grafana"):
            abort(404)
        active, ref, owner = row
        g._org_id_resolved = org
        if scope and scope not in connection_scopes(provider, owner):
            abort(404)
        g.alert_webhook_scope = scope
        if provider in _SIGNED:
            if provider == "incidentio":
                from utils.auth.token_management import get_token_data
                credentials = get_token_data(owner, provider, org_id=org, raise_on_error=True) or {}
                key = credentials.get("webhook_secret")
            else:
                key = json.loads(_store().get_secret(ref)).get("signing_key")
            if not valid_delivery(provider, request.headers, request.get_data(), key):
                abort(401)
        g.first_alert_delivery = not active
        if not active:
            cur.execute("UPDATE user_tokens SET is_active=TRUE WHERE id=%s", (connection_id,))
        conn.commit()
        return owner


def require_alert_webhook(provider):
    def decorate(fn):
        @wraps(fn)
        def wrapped(webhook_token):
            return fn(verify_connection(provider, webhook_token))
        return wrapped
    return decorate


def alert_headers():
    # Tasks only need delivery metadata. Credentials and rewritten URL headers stay out of event storage.
    return {key: request.headers[key] for key in ("Content-Type", "User-Agent", "X-Webhook-Subscription")
            if key in request.headers}
