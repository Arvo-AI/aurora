"""The Redis client sends only its listed reads, and says plainly what went wrong."""

import base64
import json

import pytest

from connectors.redis_connector import client

INFO = (
    "# Server\r\nredis_version:7.2.4\r\nredis_mode:standalone\r\nuptime_in_seconds:90\r\n"
    "# Clients\r\nconnected_clients:40\r\nmaxclients:10000\r\nblocked_clients:2\r\n"
    "# Memory\r\nused_memory:750\r\nmaxmemory:1000\r\nmaxmemory_policy:allkeys-lru\r\nmem_fragmentation_ratio:1.20\r\n"
    "# Stats\r\nkeyspace_hits:90\r\nkeyspace_misses:10\r\nevicted_keys:7\r\nrejected_connections:0\r\n"
    "# Replication\r\nrole:master\r\nconnected_slaves:1\r\nslave0:ip=10.0.0.9,port=6379,state=online,offset=5,lag=1\r\n"
    "# Keyspace\r\ndb0:keys=12,expires=3,avg_ttl=0\r\n"
)


def _server(write_reply="QUEUED", info=INFO, extra=None):
    def handler(args):
        name = args[0].upper()
        if extra and (reply := extra(args)) is not None:
            return reply
        if name in ("AUTH", "MULTI", "DISCARD", "SELECT"):
            return "OK"
        if name == "PING":
            return "PONG"
        if name == "INFO":
            return info
        if name == "DEL":
            return write_reply
        if name == "LATENCY":
            return []
        return Exception("ERR unknown command")
    return handler


# --- only reads are sent ----------------------------------------------------------------------


def test_a_command_outside_the_list_is_refused_before_anything_is_sent(fake_redis):
    server, target = fake_redis(_server())
    session = client._open(target)
    try:
        for command in (("GET", "k"), ("KEYS", "*"), ("CONFIG", "GET", "*"), ("SLOWLOG", "RESET"), ("CLIENT", "KILL", "x"),
                        ("FLUSHALL",), ("MEMORY", "PURGE"), ("CLUSTER", "RESET"), ("EVAL", "return 1", "0"), ("DEL", "k")):
            with pytest.raises(client.RedisError) as refused:
                session.call(*command)
            assert refused.value.kind == "refused"
    finally:
        session.close()
    assert server.sent() == ["AUTH"]


def test_the_suggested_permissions_cover_every_read_and_no_command_that_returns_a_value():
    allowed = {rule[1:] for rule in client.ACL_RULES.split() if rule.startswith("+")}
    for command in client.READ_COMMANDS:
        assert command.lower().replace(" ", "|") in allowed
    assert "-@all" in client.ACL_RULES.split()
    assert not any(rule.startswith("+@") for rule in client.ACL_RULES.split())
    assert not allowed & {"get", "mget", "hgetall", "lrange", "smembers", "zrange", "keys", "config", "eval", "monitor"}


# --- the login check --------------------------------------------------------------------------


@pytest.mark.parametrize("reply, expected", [
    ("QUEUED", client.LOGIN_CAN_WRITE),
    (Exception("NOPERM User aurora has no permissions to run the 'del' command"), client.LOGIN_READ_ONLY),
    (Exception("NOPERM this user has no permissions to run the 'del' command or its subcommand"), client.LOGIN_READ_ONLY),
    (Exception("NOPERM No permissions to access the 'aurora:write-check:1' key"), client.LOGIN_UNKNOWN),
    (Exception("READONLY You can't write against a read only replica."), client.LOGIN_CAN_WRITE),
    (Exception("MOVED 1234 10.0.0.2:6379"), client.LOGIN_CAN_WRITE),
    (Exception("ERR something else"), client.LOGIN_UNKNOWN),
])
def test_the_login_check_reads_the_reply_to_a_write_that_is_never_run(fake_redis, reply, expected):
    server, target = fake_redis(_server(write_reply=reply))
    facts = client.probe(target)
    assert facts["login_access"] == expected
    assert facts["version"] == "7.2.4"
    assert facts["mode"] == "standalone"
    assert facts["role"] == "primary"
    # The write is offered inside MULTI and dropped: EXEC is never sent.
    assert server.sent() == ["AUTH", "PING", "INFO", "MULTI", "DEL", "DISCARD"]
    assert server.commands[4][1].startswith("aurora:write-check:")


def test_a_login_without_multi_is_not_called_read_only(fake_redis):
    def extra(args):
        return Exception("NOPERM no permissions to run the 'multi' command") if args[0].upper() == "MULTI" else None

    server, target = fake_redis(_server(extra=extra))
    assert client.probe(target)["login_access"] == client.LOGIN_UNKNOWN
    assert "DEL" not in server.sent()


def test_a_login_that_cannot_run_info_is_not_saved(fake_redis):
    def extra(args):
        return Exception("NOPERM no permissions to run the 'info' command") if args[0].upper() == "INFO" else None

    _server_, target = fake_redis(_server(extra=extra))
    with pytest.raises(client.RedisError) as failed:
        client.probe(target)
    assert failed.value.kind == "permission"
    assert "INFO" in failed.value.message


# --- signing in -------------------------------------------------------------------------------


@pytest.mark.parametrize("reply, expected", [
    ("WRONGPASS invalid username-password pair or user is disabled.", "rejected the user name or password"),
    ("ERR AUTH <password> called without any password configured for the default user.", "has no password"),
])
def test_a_refused_sign_in_says_why_without_the_password(fake_redis, reply, expected):
    def extra(args):
        return Exception(reply) if args[0].upper() == "AUTH" else None

    _server_, target = fake_redis(_server(extra=extra))
    with pytest.raises(client.RedisError) as failed:
        client.probe(target)
    assert failed.value.kind == "auth"
    assert expected in failed.value.message
    assert "pw" not in failed.value.message.split()


def test_an_instance_that_needs_a_password_says_so(fake_redis):
    def extra(args):
        return Exception("NOAUTH Authentication required.") if args[0].upper() == "PING" else None

    server, target = fake_redis(_server(extra=extra))
    target = client.Target(host=target.host, port=target.port, tls=False)
    with pytest.raises(client.RedisError) as failed:
        client.probe(target)
    assert failed.value.message == "This instance needs a password"
    assert server.sent() == ["PING"]


def test_a_password_without_a_user_name_is_sent_alone(fake_redis):
    server, target = fake_redis(_server())
    client.ping(client.Target(host=target.host, port=target.port, tls=False, password="key"), 2)
    assert server.commands[0] == ["AUTH", "key"]


def _token(claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


class _Response:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _entra_target(target):
    return client.Target(
        host=target.host, port=target.port, tls=False, auth=client.AUTH_ENTRA,
        tenant_id="11111111-1111-1111-1111-111111111111", client_id="app-id", client_secret="app-secret",
    )


def test_entra_signs_in_with_the_object_id_and_a_token_for_redis(fake_redis, monkeypatch):
    server, target = fake_redis(_server())
    asked = {}

    def post(url, data=None, **kwargs):
        asked.update({"url": url, **data, **kwargs})
        return _Response(200, {"access_token": _token({"oid": "object-1"})})

    monkeypatch.setattr(client.requests, "post", post)
    client.ping(_entra_target(target), 2)
    assert asked["url"] == "https://login.microsoftonline.com/11111111-1111-1111-1111-111111111111/oauth2/v2.0/token"
    assert asked["scope"] == "https://redis.azure.com/.default"
    assert asked["allow_redirects"] is False
    assert server.commands[0] == ["AUTH", "object-1", _token({"oid": "object-1"})]


def test_entra_refusing_the_secret_shows_its_code_and_nothing_that_was_sent(fake_redis, monkeypatch):
    _server_, target = fake_redis(_server())
    description = "AADSTS7000215: Invalid client secret provided for app 'app-id'. Trace ID: abc"
    monkeypatch.setattr(client.requests, "post", lambda *a, **k: _Response(401, {"error": "invalid_client", "error_description": description}))
    entra = _entra_target(target)
    with pytest.raises(client.RedisError) as failed:
        client.ping(entra, 2)
    assert failed.value.message == "Microsoft Entra rejected the tenant ID, client ID or client secret (AADSTS7000215)"


def test_redis_refusing_the_service_principal_names_the_object_id_to_add(fake_redis, monkeypatch):
    def extra(args):
        return Exception("WRONGPASS invalid username-password pair") if args[0].upper() == "AUTH" else None

    _server_, target = fake_redis(_server(extra=extra))
    monkeypatch.setattr(client.requests, "post", lambda *a, **k: _Response(200, {"access_token": _token({"oid": "object-1"})}))
    entra = _entra_target(target)
    with pytest.raises(client.RedisError) as failed:
        client.ping(entra, 2)
    assert "object ID object-1" in failed.value.message
    assert "signature" not in failed.value.message


@pytest.mark.parametrize("tenant", ["", "a/b", "../common", "x y", "t?x=1"])
def test_a_tenant_that_is_not_an_id_or_a_domain_never_reaches_the_url(monkeypatch, tenant):
    monkeypatch.setattr(client.requests, "post", lambda *a, **k: pytest.fail("no request should be made"))
    target = client.Target(host="h", port=1, auth=client.AUTH_ENTRA, tenant_id=tenant, client_id="c", client_secret="s")
    with pytest.raises(client.RedisError):
        client._entra_login(target)


# --- where it connects ------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "169.254.169.254"])
def test_loopback_and_metadata_addresses_are_refused(monkeypatch, host):
    monkeypatch.setenv("CONNECTOR_ALLOW_PRIVATE_TARGETS", "true")
    with pytest.raises(client.RedisError) as failed:
        client.ping(client.Target(host=host, port=6379, tls=False), 1)
    assert failed.value.kind == "network"


@pytest.mark.parametrize("host", ["", "redis://h", "h:6379", "a b", "h/x"])
def test_a_host_must_be_a_name_or_an_address(host):
    assert client.valid_host(host) is False


def test_something_that_is_not_redis_is_reported_with_a_hint_about_tls(fake_redis):
    _server_, target = fake_redis(lambda args: b"\x15\x03\x03\x00\x02\x02\x46")
    with pytest.raises(client.RedisError) as failed:
        client.ping(target, 2)
    assert "turn TLS on" in failed.value.message


# --- the reads --------------------------------------------------------------------------------


def test_overview_reports_memory_against_its_limit_and_the_hit_rate(fake_redis):
    server, target = fake_redis(_server())
    body = client.read(target, "overview")
    assert body["memory"]["used_percent_of_maxmemory"] == 75.0
    assert body["memory"]["maxmemory_policy"] == "allkeys-lru"
    assert body["stats"]["hit_rate_percent"] == 90.0
    assert body["stats"]["evicted_keys"] == 7
    assert body["clients"] == {"connected_clients": 40, "blocked_clients": 2, "maxclients": 10000}
    assert body["replication"]["replicas"] == [{"ip": "10.0.0.9", "port": 6379, "state": "online", "offset": 5, "lag": 1}]
    assert body["keys"]["total"] == 12
    assert body["latency_spikes"] == []
    assert "cluster" not in body
    assert server.sent() == ["AUTH", "INFO", "LATENCY"]


def test_a_command_the_service_does_not_offer_costs_one_field_not_the_overview(fake_redis):
    def extra(args):
        return Exception("ERR unknown command 'LATENCY'") if args[0].upper() == "LATENCY" else None

    _server_, target = fake_redis(_server(extra=extra))
    body = client.read(target, "overview")
    assert "latency_spikes" not in body
    assert "LATENCY LATEST" in body["latency_spikes_unavailable"]
    assert body["memory"]["used_memory"] == 750


def test_the_slow_log_shows_no_argument_of_a_command_that_takes_a_password(fake_redis):
    rows = [
        [2, 1700000002, 2000, ["AUTH", "the-secret-password"], "10.0.0.5:5000", ""],
        [1, 1700000001, 1000, ["ACL", "SETUSER", "app", ">the-secret-password"], "10.0.0.5:5000", ""],
    ]
    _, target = fake_redis(_server(extra=lambda args: rows if args[0].upper() == "SLOWLOG" else None))
    body = client.read(target, "slowlog")
    assert [entry["command"] for entry in body["entries"]] == [
        "AUTH (+1 more arguments, not shown)",
        "ACL (+3 more arguments, not shown)",
    ]
    assert "secret" not in json.dumps(body)


def test_the_slow_log_shows_patterns_and_ranges_but_never_a_stored_value(fake_redis):
    rows = [
        [3, 1700000003, 250000, ["KEYS", "session:*"], "10.0.0.5:5000", "api"],
        [2, 1700000002, 900000, ["SET", "user:7", "the-secret-value", "EX", "60"], "10.0.0.6:5000", "worker"],
        [1, 1700000001, 1000, ["HSET", "user:8", "token", "another-secret"], "10.0.0.6:5001", ""],
    ]
    server, target = fake_redis(_server(extra=lambda args: rows if args[0].upper() == "SLOWLOG" else None))
    body = client.read(target, "slowlog", count=500)
    assert ["SLOWLOG", "GET", str(client.MAX_SLOWLOG_ENTRIES)] in server.commands
    assert [entry["command"] for entry in body["entries"]] == [
        "SET user:7 (+3 more arguments, not shown)",
        "KEYS session:*",
        "HSET user:8 (+2 more arguments, not shown)",
    ]
    assert body["entries"][0]["duration_ms"] == 900.0
    assert body["entries"][1]["client_name"] == "api"
    assert "secret" not in json.dumps(body)


def test_clients_are_counted_by_source_and_the_ones_that_stand_out_are_listed(fake_redis):
    listing = (
        "id=1 addr=10.0.0.5:1000 name=api user=app age=10 idle=1 flags=N db=0 qbuf=0 omem=0 tot-mem=100 cmd=get\n"
        "id=2 addr=10.0.0.5:1001 name=api user=app age=900 idle=800 flags=N db=0 qbuf=0 omem=0 tot-mem=100 cmd=get\n"
        "id=3 addr=10.0.0.6:1000 name= user=default age=5 idle=0 flags=b db=0 qbuf=0 omem=4096 tot-mem=9000 cmd=blpop\n"
    )
    _server_, target = fake_redis(_server(extra=lambda args: listing if args[0].upper() == "CLIENT" else None))
    body = client.read(target, "clients")
    assert body["connections"] == 3
    assert body["blocked"] == 1
    assert body["by_source_address"][0] == {"name": "10.0.0.5", "connections": 2}
    assert body["by_client_name"] == [{"name": "api", "connections": 2}, {"name": "(no name)", "connections": 1}]
    assert [row["addr"] for row in body["largest_output_buffers"]] == ["10.0.0.6:1000"]
    assert body["longest_idle"][0]["idle"] == 800


def _keys_server(total, noperm=()):
    names = [f"k{i}" for i in range(total)]

    def extra(args):
        name = args[0].upper()
        if name in noperm:
            return Exception(f"NOPERM no permissions to run the '{name.lower()}' command")
        if name == "SCAN":
            start = int(args[1])
            end = min(start + 200, total)
            return [str(end if end < total else 0), names[start:end]]
        if name == "TYPE":
            return b"+list\r\n"
        if name == "TTL":
            return -1
        if name == "MEMORY":
            return 100 + int(args[2][1:])
        if name == "LLEN":
            return 3
        if name == "DBSIZE":
            return total
        return None

    return _server(extra=extra)


def test_keys_are_described_without_reading_one(fake_redis):
    server, target = fake_redis(_keys_server(3))
    body = client.read(target, "scan_keys", pattern="k*", limit=10)
    assert server.commands[1] == ["SCAN", "0", "MATCH", "k*", "COUNT", "200"]
    assert body["complete"] is True
    assert body["keys_in_database"] == 3
    assert "note" not in body
    assert body["keys"][0] == {"key": "k2", "type": "list", "expires_in_seconds": None, "bytes": 102, "length": 3}
    assert set(server.sent()) == {"AUTH", "SCAN", "DBSIZE", "TYPE", "TTL", "MEMORY", "LLEN", "CLUSTER"}


def test_a_scan_stops_after_a_bounded_number_of_keys_however_large_the_instance(fake_redis):
    server, target = fake_redis(_keys_server(100_000))
    body = client.read(target, "scan_keys", pattern="nothing-matches-so-keep-going", limit=5000)
    assert body["count"] == client.MAX_KEYS
    assert body["complete"] is False
    assert "sample" in body["note"]
    assert server.sent().count("SCAN") == 1

    def never_matches(args):
        if args[0].upper() == "SCAN":
            return [str(int(args[1]) + 200), []]
        return 5 if args[0].upper() == "DBSIZE" else None

    server, target = fake_redis(_server(extra=never_matches))
    body = client.read(target, "scan_keys", pattern="x*")
    assert server.sent().count("SCAN") == 25
    assert body["keys"] == []
    assert body["complete"] is False


def test_a_command_the_login_lacks_is_tried_once_and_named(fake_redis):
    server, target = fake_redis(_keys_server(3, noperm=("MEMORY",)))
    body = client.read(target, "scan_keys")
    assert server.sent().count("MEMORY") == 1
    assert list(body["not_available"]) == ["MEMORY USAGE"]
    assert all("bytes" not in key and key["length"] == 3 for key in body["keys"])


def test_a_database_is_selected_before_reading(fake_redis):
    server, target = fake_redis(_keys_server(1))
    client.read(target, "scan_keys", db=3)
    assert server.commands[1] == ["SELECT", "3"]


@pytest.mark.parametrize("pattern", ["a\nb", "x" * 201])
def test_a_pattern_is_one_short_line(fake_redis, pattern):
    server, target = fake_redis(_keys_server(1))
    with pytest.raises(client.RedisError):
        client.read(target, "scan_keys", pattern=pattern)
    assert "SCAN" not in server.sent()


# --- clusters ---------------------------------------------------------------------------------

NODES = (
    "07c37dfeb235213a872192d90877d0cd55635b91 10.0.1.5:6379@16379,node-a.cache.example.com myself,master - 0 0 1 connected 0-8191\n"
    "67ed2db8d677e59ec4a4cefb06858cf2a1a89fa1 10.0.1.6:6379@16379,node-b.cache.example.com master - 0 1 2 connected 8192-16383 [100->-abc]\n"
    "292f8b365bb7edb5e285caf0b7e6ddc7265d2f4f 10.0.1.7:6379@16379 slave 67ed2db8d677e59ec4a4cefb06858cf2a1a89fa1 0 1 2 disconnected\n"
)


def test_cluster_nodes_are_listed_with_what_to_pass_to_read_each():
    target = client.Target(host="clustercfg.cache.example.com", port=6379)
    nodes = client._parse_nodes(NODES, target)
    assert [(n["address"], n["role"], n["slots"], n["this_node"]) for n in nodes] == [
        ("node-a.cache.example.com:6379", "primary", 8192, True),
        ("node-b.cache.example.com:6379", "primary", 8192, False),
        ("10.0.1.7:6379", "replica", 0, False),
    ]
    assert nodes[2]["link"] == "disconnected"
    assert nodes[2]["primary_id"] == "67ed2db8d677"
    # A node that announces a name is verified against it; one that does not, against the saved endpoint.
    assert nodes[1]["_node"] == client._Node("node-b.cache.example.com", 6379, "node-b.cache.example.com")
    assert nodes[2]["_node"] == client._Node("10.0.1.7", 6379, "clustercfg.cache.example.com")
    assert "_node" not in client._public_node(nodes[0])


def test_a_node_must_be_one_the_cluster_lists(fake_redis):
    server, target = fake_redis(_server(extra=lambda args: NODES if args[0].upper() == "CLUSTER" else None))
    with pytest.raises(client.RedisError) as failed:
        client.read(target, "overview", node="169.254.169.254:80")
    assert "No node of this cluster" in failed.value.message
    listed = failed.value.message.partition("Its nodes: ")[2].split(", ")
    assert listed[1] == "node-b.cache.example.com:6379"
    assert server.sent() == ["AUTH", "CLUSTER"]


def test_reading_a_node_connects_to_the_address_the_cluster_gave(fake_redis, monkeypatch):
    server, target = fake_redis(_server(extra=lambda args: NODES if args[0].upper() == "CLUSTER" else None))
    opened = []
    real_open = client._open

    def spy(target, *, node=None, **kwargs):
        opened.append(node)
        # The fake listens on one port: the node's own port is put back to it.
        return real_open(target, node=client._Node(node.host, target.port, node.server_name) if node else None, **kwargs)

    monkeypatch.setattr(client, "_open", spy)
    client.read(target, "overview", node="node-b.cache.example.com:6379")
    assert opened == [None, client._Node("node-b.cache.example.com", 6379, "node-b.cache.example.com")]


def test_an_overview_counts_the_keys_itself_when_info_leaves_the_keyspace_out(fake_redis):
    """Azure Managed Redis: INFO has no keyspace section, and names a cluster standalone."""
    info = INFO.partition("# Keyspace")[0] + "# Cluster\r\ncluster_enabled:1\r\n"
    replies = {"CLUSTER": NODES, "DBSIZE": 5}
    _, target = fake_redis(_server(info=info, extra=lambda args: replies.get(args[0].upper())))
    body = client.read(target, "overview")
    assert body["keys"] == {"total": 5, "by_database": {}}
    assert body["mode"] == "cluster"
    assert client.probe(target)["mode"] == "cluster"


def test_an_overview_of_a_cluster_says_it_describes_one_node(fake_redis):
    info = INFO.replace("redis_mode:standalone", "redis_mode:cluster") + "# Cluster\r\ncluster_enabled:1\r\n"
    _server_, target = fake_redis(_server(info=info, extra=lambda args: NODES if args[0].upper() == "CLUSTER" else None))
    body = client.read(target, "overview")
    assert len(body["cluster"]["nodes"]) == 3
    assert "one node only" in body["cluster"]["note"]
    assert '"_node"' not in json.dumps(body)


_EMPTY_READS = {"SLOWLOG": [], "CLIENT": "", "SCAN": ["0", []], "DBSIZE": 0}


@pytest.mark.parametrize("operation", ["slowlog", "clients", "scan_keys"])
def test_a_read_of_a_cluster_names_the_node_it_came_from(fake_redis, operation):
    _server_, target = fake_redis(_server(extra=lambda args: dict(_EMPTY_READS, CLUSTER=NODES).get(args[0].upper())))
    node = client.read(target, operation)["cluster_node"]
    this = next(row for row in client._parse_nodes(NODES, target) if row["this_node"])
    assert (node["address"], node["role"]) == (this["address"], this["role"])
    assert "one node of a cluster of 3" in node["note"]
    assert "node=" in node["note"]


def test_a_read_of_a_single_instance_names_no_node(fake_redis):
    server, target = fake_redis(_server(extra=lambda args: _EMPTY_READS.get(args[0].upper())))
    assert "cluster_node" not in client.read(target, "slowlog")
    assert server.sent() == ["AUTH", "SLOWLOG", "CLUSTER"]  # asked once, and the refusal is not an error


def test_a_reply_larger_than_the_limit_is_not_read(fake_redis, monkeypatch):
    monkeypatch.setattr(client, "MAX_REPLY_BYTES", 1000)
    _server_, target = fake_redis(_server(info="x" * 5000))
    with pytest.raises(client.RedisError) as failed:
        client.read(target, "overview")
    assert failed.value.kind == "too_large"
