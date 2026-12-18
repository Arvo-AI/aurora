"""Secret values are removed from an `oci` result, and the rest of it is kept."""

import pytest

from connectors.oci_connector.redact import REMOVED, URL_SETTINGS, USER_SETTINGS, names_a_secret, redact


@pytest.mark.parametrize("field", [
    "chap-secret", "bgp-md5-auth-key", "bgpMd5AuthKey", "BGP_MD5_AUTH_KEY", "token", "tokens",
    "DB_PASSWORD", "adminPassword", "dbpasswd", "client-secret", "secret-access-key", "api-key",
    "private-key-pem", "passphrase", "credentials", "keytab-content", "installation-key",
    "Authorization", "set-cookie", "auth-headers", "par-url", "webhook-url", "psk",
    # split where the word is not
    "pass-phrase", "pass_word", "user_data", "userData", "ssh-key", "ssh_authorized_keys", "entitlement-key",
    # an object's user metadata, as Object Storage returns it
    "opc-meta-deploy-note",
])
def test_a_field_named_as_a_secret_is_one(field):
    assert names_a_secret(field)


@pytest.mark.parametrize("field", [
    # identifiers and addresses that only contain the word
    "key", "keys", "region-key", "object-key", "primary-key", "public-key", "ssh-public-key",
    "api-public-key", "console-url", "lb-cookie-session-persistence-configuration",
    # pointers at a secret, which say where it is kept and not what it is
    "secret-id", "password-secret-id", "kms-key-id", "access-key-id", "vault-secret-ocid",
    "id", "display-name", "lifecycle-state", "",
])
def test_a_field_that_only_mentions_one_is_not(field):
    assert not names_a_secret(field)


def test_values_go_at_every_depth_and_everything_else_stays():
    attachment = {
        "id": "ocid1.volumeattachment.oc1..a", "iqn": "iqn.2015-12.com.oracleiaas:x", "port": 3260,
        "chap-username": "user", "chap-secret": "hunter2",
    }
    circuit = {"cross-connect-mappings": [{"bgp-md5-auth-key": "hunter2", "vlan": 100}]}
    subscriber = {"clients": [{"name": "app", "token": "hunter2"}], "usage-plans": ["ocid1.plan"]}
    assert redact({"data": [attachment, circuit, subscriber], "opc-next-page": "p2"}) == {
        "data": [
            {**attachment, "chap-secret": REMOVED},
            {"cross-connect-mappings": [{"bgp-md5-auth-key": REMOVED, "vlan": 100}]},
            {"clients": [{"name": "app", "token": REMOVED}], "usage-plans": ["ocid1.plan"]},
        ],
        "opc-next-page": "p2",
    }


def test_what_reveals_nothing_stays_under_a_secret_name():
    # Whether a secret is set, how long it must be, and where it is kept all help an investigation.
    shown = {"chap-secret": None, "is-password-required": True, "min-password-length": 12,
             "password-policy": {"name": "strict", "min-length": 12}, "token": ""}
    assert redact(shown) == {**shown, "password-policy": {"name": REMOVED, "min-length": 12}}


@pytest.mark.parametrize("service, field", sorted((s, f) for s, fields in USER_SETTINGS.items() for f in fields))
def test_free_form_settings_keep_their_names_and_lose_every_value(service, field):
    settings = {"LOG_LEVEL": "debug", "CONNECTION": "postgres://app:hunter2@db/prod", "nested": {"a": ["x", 1]}}
    assert redact({"data": {field: settings, "shape": "VM.Standard3.Flex"}}, service) == {"data": {
        field: {"LOG_LEVEL": REMOVED, "CONNECTION": REMOVED, "nested": {"a": [REMOVED, REMOVED]}},
        "shape": "VM.Standard3.Flex",
    }}


def test_the_same_field_is_ordinary_in_another_service():
    # A metric's metadata holds its unit, and a log's configuration its source.
    metric = {"data": [{"metadata": {"unit": "percent"}, "configuration": {"source": {"service": "flowlogs"}}}]}
    assert redact(metric, "monitoring") == metric
    assert redact(metric, "compute")["data"][0]["metadata"] == {"unit": REMOVED}


def test_the_input_is_not_changed():
    data = {"data": {"token": "hunter2"}}
    redact(data)
    assert data == {"data": {"token": "hunter2"}}


def test_a_field_inside_a_free_form_map_is_matched_by_its_words():
    # An audit event holds a resource as the API spells it, not as the CLI does.
    event = {"data": {"stateChange": {"current": {"extendedMetadata": {"k": "hunter2"}, "shape": "x"}}}}
    assert redact(event, "audit")["data"]["stateChange"]["current"] == {
        "extendedMetadata": {"k": REMOVED}, "shape": "x"}


@pytest.mark.parametrize("service, field", sorted((s, f) for s, fields in URL_SETTINGS.items() for f in fields))
def test_an_address_that_can_carry_a_token_keeps_its_scheme_and_host(service, field):
    shown = [{field: "https://hooks.slack.com/services/T000/B000/hunter2", "protocol": "SLACK"},
             {field: "tcp+tls://user:hunter2@logs.example.com:6514/?token=hunter2"},
             {field: "https://example.com"}, {field: "https://example.com/"},
             {field: "oncall@example.com", "protocol": "EMAIL"}, {field: None}]
    assert redact({"data": shown}, service)["data"] == [
        {field: "https://hooks.slack.com/" + REMOVED, "protocol": "SLACK"},
        {field: "tcp+tls://logs.example.com:6514/" + REMOVED},
        {field: "https://example.com"}, {field: "https://example.com/"},
        {field: "oncall@example.com", "protocol": "EMAIL"}, {field: None}]


# Put together here so that no line of this file looks like a key to a secret scanner.
_KEY_BLOCK = "-----BEGIN RSA {0}-----\nMIIE...\n-----END RSA {0}-----".format("PRIVATE KEY")


def test_a_private_key_and_a_password_in_a_url_are_removed_from_any_text():
    shown = {"data": {
        "description": "deploy key: %s" % _KEY_BLOCK,
        "freeform-tags": {"db": "postgres://app:hunter2@db.internal:5432/prod", "owner": "payments"},
        "repository-url": "https://deploy:hunter2@git.example.com/infra.git",
        "ca-certificate": "-----BEGIN CERTIFICATE-----\nMIID...\n-----END CERTIFICATE-----",
        "console-url": "https://console.example.com/a:b@c",
    }}
    assert redact(shown)["data"] == {
        "description": REMOVED,
        "freeform-tags": {"db": "postgres://app:%s@db.internal:5432/prod" % REMOVED, "owner": "payments"},
        "repository-url": "https://deploy:%s@git.example.com/infra.git" % REMOVED,
        "ca-certificate": shown["data"]["ca-certificate"],
        "console-url": shown["data"]["console-url"],
    }


@pytest.mark.parametrize("written, shown", [
    ("redis://:hunter2@cache.example.com:6379", "redis://:%s@cache.example.com:6379" % REMOVED),
    ("postgres://app:p@ss@db.internal/prod", "postgres://app:%s@db.internal/prod" % REMOVED),
    ("amqp://guest:guest@mq:5672 and http://proxy:3128", "amqp://guest:%s@mq:5672 and http://proxy:3128" % REMOVED),
    ("https://example.com:8443/path?mail=a@b.example", "https://example.com:8443/path?mail=a@b.example"),
    ("https://example.com:8443?mail=a@b.example", "https://example.com:8443?mail=a@b.example"),
    ("https://objectstorage.us-ashburn-1.oraclecloud.com/p/Zx9_aBcDeFgHiJkLmNoPqRsT/n/ns/b/logs/o/a.gz",
     "https://objectstorage.us-ashburn-1.oraclecloud.com/p/%s/n/ns/b/logs/o/a.gz" % REMOVED),
    ("GET /p/Zx9_aBcDeFgHiJkLmNoPqRsT/n/ns/b/logs/o/a.gz", "GET /p/%s/n/ns/b/logs/o/a.gz" % REMOVED),
    ("/n/ns/b/bucket/o/p/q/n/file", "/n/ns/b/bucket/o/p/q/n/file"),
    ("https://backend.example.com/v1/orders?api_key=hunter2&page=2",
     "https://backend.example.com/v1/orders?api_key=%s&page=2" % REMOVED),
    ("/hook?X-Amz-Signature=abc123&sort=asc#top", "/hook?X-Amz-Signature=%s&sort=asc#top" % REMOVED),
    ("limit=10 and page=2", "limit=10 and page=2"),
    ("ALTER USER app IDENTIFIED BY hunter2 ACCOUNT UNLOCK", "ALTER USER app IDENTIFIED BY %s ACCOUNT UNLOCK" % REMOVED),
    ("create user 'app'@'%' identified  by 'hunter 2';", "create user 'app'@'%%' identified  by %s;" % REMOVED),
    ('alter user sys identified by values "S:ABCDEF"', "alter user sys identified by values %s" % REMOVED),
    ("SELECT name FROM users WHERE identified = 1", "SELECT name FROM users WHERE identified = 1"),
    ("ALTER USER app IDENTIFIED BY newpw REPLACE oldpw;", "ALTER USER app IDENTIFIED BY %s REPLACE %s;" % (REMOVED, REMOVED)),
    ("https://fn.example.net/api/ingest?code=hunter2&jwt=eyJhbGci", "https://fn.example.net/api/ingest?code=%s&jwt=%s" % (REMOVED, REMOVED)),
    # A query is not part of the authority, so its `user:x@` is no password.
    ("https://host.test?contact=user:x@example.test", "https://host.test?contact=user:x@example.test"),
    ("https://host.test#user:x@example.test", "https://host.test#user:x@example.test"),
    # A JDBC URL passes its options after semicolons.
    ("jdbc:sqlserver://db.example.com:1433;user=app;password=hunter2;encrypt=true",
     "jdbc:sqlserver://db.example.com:1433;user=app;password=%s;encrypt=true" % REMOVED),
])
def test_a_password_or_request_token_inside_an_address_is_removed(written, shown):
    assert redact({"data": {"note": written}})["data"]["note"] == shown


def test_what_terraform_printed_and_what_it_manages_lose_their_values():
    shown = redact({"data": {"items": [
        {"output-name": "db_admin_password", "output-value": "hunter2", "is-sensitive": True},
        {"resource-name": "app", "attributes": {"metadata.user_data": "hunter2", "state": "RUNNING"}},
    ]}}, "resource-manager")["data"]["items"]
    assert shown[0] == {"output-name": "db_admin_password", "output-value": REMOVED, "is-sensitive": True}
    assert shown[1] == {"resource-name": "app", "attributes": {"metadata.user_data": REMOVED, "state": REMOVED}}


def test_a_cache_users_acl_string_and_what_a_health_check_sends_are_removed():
    assert redact({"data": {"name": "app", "acl-string": "on >hunter2 ~* +@all"}}, "redis")["data"] == {
        "name": "app", "acl-string": REMOVED}
    assert redact({"data": {"request-data": "QVVUSCBodW50ZXIy", "response-data": "K09L"}}, "nlb")["data"] == {
        "request-data": REMOVED, "response-data": "K09L"}
    # The same names are ordinary fields in a service where nobody keeps a secret in them.
    assert redact({"data": {"attributes": {"state": "UP"}}}, "network")["data"] == {"attributes": {"state": "UP"}}


def test_a_gateways_added_values_a_sql_jobs_binds_and_a_process_command_line_are_removed():
    assert redact({"data": {"set-headers": {"items": [{"name": "X-Api-Key", "values": ["hunter2"]}]}}},
                  "api-gateway")["data"] == {"set-headers": {"items": [{"name": "X-Api-Key", "values": [REMOVED]}]}}
    assert redact({"data": {"in-binds": [{"position": 1, "values": ["hunter2"]}]}},
                  "database-management")["data"] == {"in-binds": [{"position": 1, "values": [REMOVED]}]}
    assert redact({"data": {"items": [{"pid": 7, "command": "mysql -phunter2", "cpu-usage": 91.5}]}},
                  "opsi")["data"] == {"items": [{"pid": 7, "command": REMOVED, "cpu-usage": 91.5}]}
    assert redact({"data": {"awr-mailbox-url": "https://objectstorage.example.com/p/x/n/ns/b/awr/o/"}},
                  "opsi")["data"] == {"awr-mailbox-url": "https://objectstorage.example.com/" + REMOVED}
