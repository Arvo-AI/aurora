"""What the OCI connector assumes about the real `oci` CLI (3.99.0).

Skipped without the CLI (`oci` on PATH and /opt/oci-cli/bin/python, as the
production images install it). Requests go to a stub on 127.0.0.1 and never to
Oracle; the suite is meant to run with no network at all.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

import pytest

from _oci_cli_stub import (
    KEY_ID, StubApi, cli_available, cli_python, parse_authorization, run_oci, sdk_sign,
    signing_key_id, token_blob,
)
from connectors.oci_connector.exec_env import (
    OCI_CLI_HOME, build_oci_env, finish_oci_result, parse_oci_command,
)
from connectors.oci_connector.redact import URL_SETTINGS, USER_SETTINGS, names_a_secret, redact
from connectors.oci_connector.signer import signed_get_headers
from utils.security.oci_cli_grammar import (
    CONNECTOR_SERVICES, ROOT_BOOLEAN_OPTIONS, ROOT_VALUE_OPTIONS, STREAMED_READS, oci_connector_rejection,
    oci_read_rejection,
)

pytestmark = pytest.mark.skipif(
    not cli_available(), reason="the oci CLI (/opt/oci-cli) is not installed here"
)

# The start of each script below: `leaves()` gives (path, command) for every
# command of the CLI, or of the services named in `only`.
_EVERY_COMMAND = """
import importlib, inspect, json, pkgutil, re, sys, click, oci
from oci_cli import dynamic_loader
from oci_cli.cli_root import cli
dynamic_loader.load_all_services()
def leaves(command=cli, path=(), only=None):
    if not isinstance(command, click.Group):
        yield list(path), command
        return
    context = click.Context(command)
    for name in command.list_commands(context):
        child = command.get_command(context, name)
        if child is not None and (path or only is None or name in only):
            yield from leaves(child, path + (name,), only)
"""

# The root options with their arity, then every command with whether it takes a
# positional argument and which of its options the CLI opens as a file.
_DUMP_COMMANDS = _EVERY_COMMAND + """
commands = [[path, any(isinstance(p, click.Argument) for p in command.params),
             [o for p in command.params if isinstance(p, click.Option)
              and isinstance(p.type, (click.File, click.Path)) for o in p.opts]]
            for path, command in leaves()]
print(json.dumps({"root": [[list(p.opts) + list(p.secondary_opts), bool(getattr(p, "is_flag", False))]
                           for p in cli.params], "commands": commands}))
"""


# The HTTP method behind each command that is named like a read. A command's
# source names its client module and the operations it calls; the SDK client's
# source names each operation's method. A command wrapped in a helper gives no
# method and is left out.
_DUMP_READ_METHODS = _EVERY_COMMAND + """
methods = {}
for module in pkgutil.iter_modules(oci.__path__):
    try:
        package = importlib.import_module("oci." + module.name)
    except Exception:
        continue
    for name, client in vars(package).items():
        if isinstance(client, type) and name.endswith("Client"):
            for operation, function in vars(client).items():
                found = callable(function) and re.search(r'method = "(\\w+)"', inspect.getsource(function))
                if found:
                    methods[module.name, operation] = found.group(1)
reads = []
for path, command in leaves():
    if re.match(r"(list|get|summarize|search|head)\\b|structured-search|free-text-search|request-", path[-1]):
        source = inspect.getsource(command.callback)
        modules = re.findall(r"build_client\\('(\\w+)'", source)
        sent = {methods[m, op] for m in modules for op in re.findall(r"client\\.(\\w+)", source)
                if (m, op) in methods}
        reads.append([path, sorted(sent)])
print(json.dumps(reads))
"""

# What each command of the services on stdin can return: the command's path,
# the SDK module and operations it calls, each operation's response type, and
# every model of those modules as {field: [type, description]} with its subclasses.
_DUMP_FIELDS = _EVERY_COMMAND + """
commands, modules = [], set()
for path, command in leaves(only=set(json.load(sys.stdin))):
    source = inspect.getsource(command.callback)
    used = sorted(set(re.findall(r"build_client\\('(\\w+)'", source)))
    modules.update(used)
    commands.append([path, used, sorted(set(re.findall(r"client\\.(\\w+)", source)))])
responses, models = {}, {}
for module in sorted(modules):
    package = importlib.import_module("oci." + module)
    responses[module] = {}
    for name, client in vars(package).items():
        if isinstance(client, type) and name.endswith("Client"):
            for operation, function in vars(client).items():
                found = callable(function) and re.search(r'response_type="([^"]+)"', inspect.getsource(function))
                if found:
                    responses[module][operation] = found.group(1)
    classes = [c for c in vars(importlib.import_module("oci." + module + ".models")).values() if isinstance(c, type)]
    models[module] = {}
    for model in classes:
        try:
            made = model()
        except Exception:
            continue
        fields = {name: [made.swagger_types.get(name, ""),
                         re.sub(r"\\s+", " ", inspect.getdoc(getattr(model, name, None)) or "")[:600]]
                  for name in getattr(made, "attribute_map", {})}
        models[module][model.__name__] = [fields, [c.__name__ for c in classes if c is not model and issubclass(c, model)]]
print(json.dumps({"commands": commands, "responses": responses, "models": models}))
"""

# Free-form maps a read of these services returns and the connector passes on.
# Tags and security attributes are everywhere and are the customer's own
# labels: a secret kept in one is the documented limit of removing by name.
_KEPT_MAPS_EVERYWHERE = {"defined-tags", "freeform-tags", "system-tags", "security-attributes"}
# The rest, each looked at: what an audit event or a log line recorded (their
# keys are still searched for secret names), metric dimensions, hardware and
# maintenance details, connection strings without passwords, search matches,
# the expressions a gateway passes its authorizer, a bastion session's
# connection hint, a database's details as Ops Insights copies them, the
# settings of a Service Connector Hub plugin (the OCIDs of its source).
KEPT_MAPS = {
    "api-gateway": {"parameters"},
    "audit": {"additional-details", "current", "headers", "parameters", "payload", "previous"},
    "bastion": {"ssh-metadata"},
    "compute": {"additional-data", "additional-details", "config-map", "defined-tags-filter",
                "impacted-component-details", "lifecycle-details"},
    "compute-management": {"config-map", "defined-tags-filter"},
    "database-management": {"additional-details", "dimensions", "metadata", "plan-stats"},
    "db": {"action-params", "additional-attributes", "all-connection-strings"},
    "fn": {"metadata"},
    "logging": {"parameters"},
    "logging-search": {"data"},
    "monitoring": {"dimensions"},
    "network": {"attributes"},
    "opsi": {"db-additional-details", "group-by", "metadata"},
    "psql": {"metadata"},
    "sch": {"config-map"},
    "search": {"additional-details", "highlights", "identity-context"},
    "vn-monitoring": {"attributes"},
}
# Text fields whose name or description could mean a secret or a payload, each
# looked at and found to be neither: endpoints and console addresses, public
# certificates, names of keys and of headers, descriptions that only warn
# against "confidential information", option and dimension values, engine
# settings and their defaults, policy statements, schema definitions, proxy
# and backend addresses (a password or a secret query parameter in one is
# removed by shape), database parameter values, alert log lines, AWR reports
# and SQL plans (SQL is shown as the database recorded it, less a password
# after IDENTIFIED BY). A field named `...-id`
# points at a resource and is not listed.
_SUSPECT_TEXT = r"passw|passphrase|secret|token|credential|private key|api key|apikey|bearer|basic auth|webhook" \
                r"|pre-?authenticated|wallet|connection string"
_SUSPECT_NAME = r"header|body|script|user-?data|payload|contents?$|^text$|values?$|data$|endpoint$|url$" \
                r"|uri$|command|argument|config$|^key$|-key$|cert|file$|string$|output|proxy$|params?$" \
                r"|options?$|statement|template$|^args$|cookie|propert"
REVIEWED_TEXT = {
    "announce": {"description", "value"},
    "api-gateway": {"allowed-headers", "artifact-url", "audiences", "body", "cache-key", "certificate", "description",
                    "endpoint", "entity-uri", "exposed-headers", "intermediate-certificates", "issuers", "key", "uri",
                    "url", "value"},
    "bastion": {"entity-uri", "public-key-content"},
    "ce": {"description", "entity-uri", "ipv6-endpoint", "key", "open-id-connect-discovery-endpoint",
           "open-id-connect-discovery-key", "private-endpoint", "processor-description", "public-endpoint",
           "ssh-public-key", "value", "vcn-hostname-endpoint"},
    "certificates": {"certificate-authority-name", "certificate-name"},
    "compute": {"capacity-config", "connection-string", "contact-url", "default-value", "description",
                "descriptor-type", "gpu-description", "local-disk-description", "processor-description",
                "publisher-logo-url", "value", "values", "vnc-connection-string"},
    "container-instances": {"entity-uri", "image-url", "option", "options", "processor-description", "value"},
    "database-management": {"attribute-value", "begin-value", "connection-uri", "content", "default-value",
                            "description", "dimension-value", "display-value", "end-value", "entity-uri",
                            "interval-value", "key", "message-content", "metadata", "options", "possible-values",
                            "previous-value", "profile", "query-key", "script", "sql-key", "user-name", "value"},
    "db": {"a2a-url", "additional-cdb-params", "apex-url", "cdb-default", "cdb-ip-default",
           "certificate-directory-name", "connection-string", "corporate-proxy", "database-transforms-url",
           "db-version", "default-value", "description", "description-summary", "directory-name", "essbase-url",
           "graph-studio-url", "internet-proxy", "key-store-wallet-name", "kms-rest-endpoint",
           "machine-learning-notebook-url", "machine-learning-user-management-url", "mcp-url", "mongo-db-url",
           "multi-rack-configuration-file", "okv-kms-key", "okv-uri", "options", "ords-url", "parameter-values",
           "pdb-default", "pdb-ip-default", "private-endpoint", "public-endpoint", "service-console-url",
           "service-endpoint-uri", "spatial-studio-url", "sql-dev-web-url", "target-db-version", "value", "vault-uri"},
    "disaster-recovery": {"entity-uri"},
    "dns": {"description", "rdata", "self-uri", "template"},
    "events": {"description"},
    "fn": {"description", "entity-uri", "invoke-endpoint", "metadata"},
    # Connections to other systems: their endpoints and connection strings (a
    # password in one is removed by shape), public certificates, user names,
    # wallet paths on a database host, and the names of credential store aliases.
    "goldengate": {"adb-wallet-path", "alias-name", "base-url", "bucket", "certificate", "certificate-content",
                   "cluster-endpoint", "connection-string", "connection-url", "default-base-url", "deployment-url",
                   "description", "endpoint", "endpoint-url", "entity-uri", "jndi-provider-url", "key", "model-key",
                   "namespace", "next-maintenance-description", "path", "public-key", "public-key-fingerprint",
                   "region", "rest-endpoint", "source-wallet-path", "ssl-cert", "ssl-server-certificate",
                   "supported-technologies-url", "target-wallet-path", "tls-ca-file", "uri", "url", "username",
                   "workspace-url"},
    "health-checks": {"geo-key", "key", "results-url"},
    "integration": {"entity-uri", "instance-design-time-url", "instance-url"},
    "iam": {"db-user-name", "description", "entity-uri", "home-region-key", "home-region-url", "key", "metadata",
            "metadata-url", "possible-values", "redirect-url", "region-key", "regional-url", "signing-certificate",
            "statements", "upi-idcs-compatibility-layer-endpoint", "url", "value", "values"},
    "kms": {"crypto-endpoint", "external-vault-endpoint-url", "idcs-account-name-url", "management-endpoint"},
    "lb": {"attribute-value", "ca-certificate", "certificate-name", "cookie-name", "description", "header", "host",
           "path", "protocol", "public-certificate", "query", "request-id-header", "response-body-regex"},
    "limits": {"description", "external-location-supported-subscriptions", "statements", "supported-subscriptions"},
    "logging": {"description", "endpoint", "entity-uri"},
    "monitoring": {"body", "description"},
    "mysql": {"binlog-row-value-options", "contents", "default-authentication-plugin", "description", "entity-uri",
              "key", "value"},
    "network": {"description", "error-description", "key", "template", "value"},
    "nlb": {"entity-uri", "response-body-regex", "response-data"},
    "nosql": {"ddl-statement", "default-value", "entity-uri", "primary-key", "shard-key"},
    "ons": {"api-endpoint", "description"},
    "opsi": {"begin-value", "content", "default-value", "description", "end-value", "enterprise-manager-console-url",
             "entity-uri", "max-value", "min-value", "plan-content", "plan-description", "possible-values",
             "previous-value", "sql-command", "text", "value"},
    "os": {"entity-uri", "name", "object-name"},
    "psql": {"allowed-values", "ca-certificate", "config-key", "default-config-value", "description", "entity-uri",
             "overriden-config-value"},
    "queue": {"entity-uri", "messages-endpoint"},
    "redis": {"config-key", "config-value", "default-config-value", "description", "entity-uri"},
    "sch": {"description", "entity-uri", "value"},
    "resource-manager": {"api-endpoint", "clone-url", "description", "email", "entity-uri", "long-description",
                         "output-name", "output-type", "repository-url"},
    "streaming": {"entity-uri", "messages-endpoint"},
    "usage-api": {"description", "key", "value"},
    "vn-monitoring": {"description", "entity-uri", "policy-statements", "route-analysis-description",
                      "transformation-description"},
    "waf": {"allowed-http-methods", "args", "body-inspection-size-limit-exceeded-action-name", "description",
            "entity-uri", "key", "request-cookies", "template", "text", "value"},
    "work-requests": {"entity-uri"},
}
_PLAIN_TYPES = {"list", "dict", "str", "int", "float", "bool", "object", "datetime", "date", "bytes", "stream"}


def _passed_on(sdk) -> tuple:
    """``(maps, text)`` by service: the fields a read the connector runs can return and redact keeps.

    The walk follows the SDK's response models as `redact` follows the JSON:
    it does not go below a field whose value is removed.
    """
    maps, text = {}, {}
    for path, modules, operations in sdk["commands"]:
        service = path[0]
        if oci_connector_rejection(["oci", *path]):
            continue
        gone = USER_SETTINGS.get(service, set()) | URL_SETTINGS.get(service, set())
        for module in modules:
            models = sdk["models"][module]
            for operation in operations:
                seen, todo = set(), re.findall(r"\w+", sdk["responses"][module].get(operation, ""))
                while todo:
                    name = todo.pop()
                    if name in seen or name not in models:
                        continue
                    seen.add(name)
                    todo.extend(models[name][1])
                    for field, (kind, described) in models[name][0].items():
                        field = field.replace("_", "-")
                        if field in gone or names_a_secret(field):
                            continue
                        inner = [word for word in re.findall(r"\w+", kind) if word not in _PLAIN_TYPES]
                        todo.extend(inner)
                        if inner:
                            continue
                        if kind.startswith("dict(") or kind == "object":
                            maps.setdefault(service, set()).add(field)
                        elif field.rsplit("-", 1)[-1] in ("id", "ids"):
                            continue  # it points at a resource
                        elif "str" in kind and "Allowed values for" not in described and (
                                re.search(_SUSPECT_TEXT, described, re.I) or re.search(_SUSPECT_NAME, field, re.I)):
                            text.setdefault(service, set()).add(field)
    return maps, text


# One response model for each command a reviewer found returning a planted
# secret, printed as the CLI prints it.
_DUMP_PLANTED = """
import json, oci
from oci_cli import cli_util
core, P = oci.core.models, "PLANTED"
shown = [
    ["fn", oci.functions.models.Function(config={"DB": P})],
    ["compute", core.IScsiVolumeAttachment(chap_secret=P, chap_username="u")],
    ["api-gateway", oci.apigateway.models.Subscriber(clients=[oci.apigateway.models.Client(name="c", token=P)])],
    ["resource-manager", oci.resource_manager.models.Stack(variables={"v": P})],
    ["resource-manager", oci.resource_manager.models.Job(variables={"v": P})],
    ["container-instances", oci.container_instances.models.Container(environment_variables={"E": P})],
    ["network", core.VirtualCircuit(cross_connect_mappings=[core.CrossConnectMapping(bgp_md5_auth_key=P)])],
    ["compute", core.Instance(metadata={"user_data": P}, extended_metadata={"a": {"b": P}}, ipxe_script=P)],
    # Found by walking every field of the services the connector reads.
    ["container-instances", oci.container_instances.models.Container(command=[P], arguments=["--db", P])],
    ["container-instances", oci.container_instances.models.ContainerConfigFileVolume(
        configs=[oci.container_instances.models.ContainerConfigFile(file_name="app.conf", data=P)])],
    ["ce", oci.container_engine.models.Addon(
        configurations=[oci.container_engine.models.AddonConfiguration(key="k", value=P)])],
    ["fn", oci.functions.models.Application(config={"X": P}, syslog_url="tcp://logs.example.com/" + P)],
    ["health-checks", oci.healthchecks.models.HttpMonitor(headers={"apikey": P})],
    ["iam", oci.identity.models.Saml2IdentityProvider(freeform_attributes={"clientId": P})],
    ["lb", oci.load_balancer.models.RuleSet(items=[
        oci.load_balancer.models.AddHttpRequestHeaderRule(header="X-Origin-Verify", value=P)])],
    ["ons", oci.ons.models.Subscription(endpoint="https://hooks.example.com/services/T0/B0/" + P)],
    ["os", oci.object_storage.models.Bucket(metadata={"note": P})],
    ["resource-manager", oci.resource_manager.models.GitConfigSource(
        repository_url="https://deploy:" + P + "@git.example.com/infra.git")],
    # Found by a second review, in fields whose names the walk did not look at then.
    ["resource-manager", oci.resource_manager.models.JobOutputSummary(output_name="db_password", output_value=P)],
    ["resource-manager", oci.resource_manager.models.AssociatedResourceSummary(attributes={"metadata.user_data": P})],
    ["redis", oci.redis.models.OciCacheUser(name="app", acl_string="on >" + P + " ~* +@all")],
    ["nlb", oci.network_load_balancer.models.HealthChecker(request_data=P)],
    ["db", oci.database.models.BackupDestinationDetails(internet_proxy="http://:" + P + "@proxy.example.com:3128")],
    # The services added after that review.
    ["api-gateway", oci.apigateway.models.SetHeaderPolicyItem(name="X-Api-Key", values=[P])],
    ["api-gateway", oci.apigateway.models.HTTPBackend(url="https://backend.example.com/v1?api_key=" + P)],
    ["database-management", oci.database_management.models.JobInBind(position=1, values=[P])],
    ["database-management", oci.database_management.models.AwrDbSqlReport(
        content="alter user app identified by " + P)],
    ["opsi", oci.opsi.models.TopProcessesUsage(command="mysql -p" + P)],
    ["opsi", oci.opsi.models.AwrHub(awr_mailbox_url="https://objectstorage.example.com/p/" + P + "/n/ns/b/awr/o/")],
    # Integration pipelines and failover.
    ["goldengate", oci.golden_gate.models.KafkaConnection(
        producer_properties="sasl.jaas.config=... password=" + P, consumer_properties=P)],
    ["goldengate", oci.golden_gate.models.PostgresqlConnection(
        additional_attributes=[oci.golden_gate.models.NameValuePair(name="sslpassword", value=P)])],
    ["goldengate", oci.golden_gate.models.AzureSynapseConnection(
        connection_string="jdbc:sqlserver://ws.sql.azuresynapse.net:1433;user=app;password=" + P + ";encrypt=true")],
    ["goldengate", oci.golden_gate.models.JavaMessageServiceConnection(
        jndi_provider_url="tcp://jms:" + P + "@myjms.example.com:61616")],
    ["disaster-recovery", oci.disaster_recovery.models.RunLocalScriptUserDefinedStep(
        script_command="/opt/failover.sh --db-pass " + P)],
    ["disaster-recovery", oci.disaster_recovery.models.InvokeFunctionStep(request_body='{"token": "' + P + '"}')],
]
print(json.dumps([[service, {"data": cli_util.to_dict(model)}] for service, model in shown]))
"""

# Services with reads the CLI sends as a POST: each is a query (a search, a
# metrics or usage request, a paged listing). A service that appears here for
# the first time has a read-named command to look at before it is allowed.
POST_QUERY_SERVICES = {
    "apm-config", "bds", "cloud-bridge", "data-catalog", "devops", "identity-domains", "logging-search",
    "marketplace", "monitoring", "network", "os-management-hub", "redis", "resource-manager", "search",
    "stack-monitoring", "usage-api",
}
# Those the connector runs, each a search, a metrics or usage request or a
# listing sent with its filter in the body.
CONNECTOR_POST_QUERIES = {
    ("logging-search", "search-logs"),
    ("monitoring", "alarm-suppression", "summarize-alarm-suppression-history"),
    ("monitoring", "metric", "list"),
    ("network", "drg", "get-all-drg-attachments"),
    ("network", "ipam", "get-vcn-overlap"),
    ("network", "ipam", "list-ip-inventory"),
    ("redis", "oci-cache-config-set", "associated-oci-cache-cluster-summary", "list-associated-oci-cache-clusters"),
    ("redis", "oci-cache-user", "attached-oci-cache-cluster", "list-attached-redis-clusters"),
    ("redis", "redis-cluster", "attached-oci-cache-user", "list"),
    ("resource-manager", "stack", "list-resource-drift-details"),
    ("search", "resource", "free-text-search"),
    ("usage-api", "usage-summary", "request-summarized-usages"),
}


@pytest.fixture(scope="module")
def cli():
    return cli_python(_DUMP_COMMANDS)


@pytest.fixture(scope="module")
def passed_on():
    return _passed_on(cli_python(_DUMP_FIELDS, json.dumps(sorted(CONNECTOR_SERVICES))))


@pytest.fixture
def stub():
    api = StubApi()
    yield api
    api.close()


@pytest.fixture
def env():
    return build_oci_env(token_blob(), os.environ)


# --- The grammar's tables (utils/security/oci_cli_grammar.py) ---


@pytest.mark.parametrize("is_flag,table", [(False, ROOT_VALUE_OPTIONS), (True, ROOT_BOOLEAN_OPTIONS)],
                         ids=["value", "boolean"])
def test_root_option_table_matches_the_installed_cli(cli, is_flag, table):
    # The arity matters: a boolean taken as value-taking would swallow the action after it.
    installed = {name for names, flag in cli["root"] if flag == is_flag for name in names}
    assert installed == set(table)


def test_no_command_takes_a_positional_argument(cli):
    # So the leading run of plain words is the command path, and its last word the action.
    assert [path for path, positional, _ in cli["commands"] if positional] == []


def _reads_with_file_options(cli):
    return [(path, names) for path, _, names in cli["commands"]
            if names and oci_read_rejection(["oci", *path]) == ""]


def test_every_file_option_of_a_read_is_treated_as_a_file(cli):
    missed = [(path, name) for path, names in _reads_with_file_options(cli) for name in names
              if "names a local file" not in oci_read_rejection(["oci", *path, name, "x"])]
    assert missed == []


def test_the_reads_that_may_stream_a_body_are_the_named_ones(cli):
    streamed = {tuple(path) for path, names in _reads_with_file_options(cli)
                if "--file" in names and oci_read_rejection(["oci", *path, "--file", "-"]) == ""}
    assert streamed == set(STREAMED_READS)


@pytest.fixture(scope="module")
def not_gets():
    return {tuple(path) for path, sent in cli_python(_DUMP_READ_METHODS)
            if set(sent) - {"GET", "HEAD"} and oci_read_rejection(["oci", *path]) == ""}


def test_a_read_that_is_not_sent_as_a_get_is_a_query_in_a_reviewed_service(not_gets):
    # `generative-ai-inference ... summarize-text` is named like a read and runs a model.
    assert {path[0] for path in not_gets} == POST_QUERY_SERVICES


def test_each_read_the_connector_sends_as_a_post_was_looked_at(not_gets):
    # By the whole command, so a new one in a service already listed is looked at too.
    assert {path for path in not_gets if path[0] in CONNECTOR_SERVICES} == CONNECTOR_POST_QUERIES


def test_every_service_the_connector_reads_is_one_the_cli_has(cli):
    assert CONNECTOR_SERVICES <= {path[0] for path, _, _ in cli["commands"]}
    assert set(USER_SETTINGS) | set(URL_SETTINGS) | set(KEPT_MAPS) | set(REVIEWED_TEXT) <= CONNECTOR_SERVICES


def test_every_free_form_map_a_read_returns_is_removed_or_was_looked_at(passed_on):
    # A map takes any name for a secret: a function's `config`, a monitor's `headers`.
    maps, _ = passed_on
    unknown = {service: found - _KEPT_MAPS_EVERYWHERE - KEPT_MAPS.get(service, set())
               for service, found in maps.items()}
    assert {service: sorted(found) for service, found in unknown.items() if found} == {}


def test_every_text_field_that_could_hold_a_secret_is_removed_or_was_looked_at(passed_on):
    _, text = passed_on
    unknown = {service: found - REVIEWED_TEXT.get(service, set()) for service, found in text.items()}
    assert {service: sorted(found) for service, found in unknown.items() if found} == {}


def test_the_lists_of_fields_looked_at_name_nothing_the_cli_no_longer_returns(passed_on):
    maps, text = passed_on
    stale = {service: sorted(names - found.get(service, set()))
             for listed, found in ((KEPT_MAPS, maps), (REVIEWED_TEXT, text))
             for service, names in listed.items() if names - found.get(service, set())}
    assert stale == {}


def test_the_secrets_a_reviewer_planted_are_removed_from_what_the_cli_prints():
    for service, shown in cli_python(_DUMP_PLANTED):
        assert "PLANTED" in json.dumps(shown)
        assert "PLANTED" not in json.dumps(redact(shown, service)), shown


# --- The environment (connectors/oci_connector/exec_env.py) ---


def test_product_environment_signs_a_request_and_leaves_no_home_directory(stub, env):
    result = run_oci(["iam", "region", "list", "--endpoint", stub.url], env)
    assert result.returncode == 0, result.stderr
    assert signing_key_id(stub.seen[0]) == KEY_ID
    assert "[Y/n]" not in result.stdout + result.stderr  # no offer to create a config file
    assert not os.path.exists(OCI_CLI_HOME)


def test_an_rc_file_under_home_redirects_signed_requests(stub, env, tmp_path):
    """Why HOME does not exist: a `[DEFAULT]` endpoint in ~/.oci/oci_cli_rc takes the signed
    request although OCI_CLI_RC_FILE is /dev/null and the command names no endpoint."""
    (tmp_path / ".oci").mkdir()
    (tmp_path / ".oci" / "oci_cli_rc").write_text(f"[DEFAULT]\nendpoint = {stub.url}\n")
    result = run_oci(["iam", "region", "list", "--no-retry"], {**env, "HOME": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    assert signing_key_id(stub.seen[0]) == KEY_ID


def test_the_runtime_user_cannot_create_the_home_directory():
    if os.geteuid() == 0:
        pytest.skip("root can create any directory")
    with pytest.raises(OSError):
        os.mkdir(OCI_CLI_HOME)


def test_a_secret_the_api_returns_does_not_reach_the_agent(stub, env):
    stub.body = json.dumps([{"attachmentType": "iscsi", "id": "ocid1.volumeattachment.oc1..a",
                             "chapUsername": "u", "chapSecret": "PLANTED"}]).encode()
    # The query asks for the bare value, which nothing downstream could recognise as a secret.
    argv, output = parse_oci_command(
        "oci compute volume-attachment list --compartment-id x "
        "--query 'data[0].\"chap-secret\"' --raw-output")
    result = run_oci([*argv[1:], "--endpoint", stub.url], env)
    assert result.returncode == 0, result.stderr
    assert '"chap-secret": "PLANTED"' in result.stdout  # run without the query, the CLI prints the field
    assert finish_oci_result(output, 0, result.stdout, "") == (0, "[removed by Aurora]\n", "")


@pytest.mark.parametrize("option", ["--AUTH", "--aut", "--endp"])
def test_option_names_are_exact(stub, env, option):
    # The connector refuses `--auth` and `--endpoint` by exact name, so the CLI must not
    # accept another spelling of them.
    result = run_oci(["iam", "region", "list", "--endpoint", stub.url, option, "x"], env)
    assert result.returncode == 2
    assert stub.seen == []


# --- The in-house signer (connectors/oci_connector/signer.py) ---


def test_in_house_signer_is_byte_identical_to_the_sdk_signer():
    url = ("https://identity.us-ashburn-1.oci.oraclecloud.com/20160918/compartments"
           "?compartmentId=ocid1.tenancy.oc1..aaaa&limit=100&accessLevel=ACCESSIBLE")
    ours = signed_get_headers(url, KEY_ID, token_blob()["private_key"],
                              datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc))
    sdk = sdk_sign(url, ours["date"], ["(request-target)", "host", "date"])
    # Same fields and signature (PKCS#1 v1.5 is deterministic); only their order in the header differs.
    assert (sdk["date"], sdk["host"], parse_authorization(sdk["authorization"])) == \
           (ours["date"], ours["host"], parse_authorization(ours["authorization"]))
