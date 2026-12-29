---
name: redis
id: redis
description: "Read-only look inside a Redis instance (AWS ElastiCache or MemoryDB, Azure Cache for Redis, Azure Managed Redis, Valkey): memory, evictions, slow commands, clients, replication and key sizes during root cause analysis"
category: infrastructure
connection_check:
  method: is_connected_function
  module: chat.backend.agent.tools.redis_tool
  function: is_redis_connected
tools:
  - redis_list_instances
  - redis_overview
  - redis_slowlog
  - redis_clients
  - redis_scan_keys
index: "Redis from inside -- memory, evictions, slow log, clients, replication, key sizes (ElastiCache, MemoryDB, Azure)"
rca_priority: 8
allowed-tools: redis_list_instances, redis_overview, redis_slowlog, redis_clients, redis_scan_keys
metadata:
  author: aurora
  version: "1.0"
---

# Redis Integration

These tools read a Redis instance from inside. They are read-only: each sends a fixed set of commands, there is no tool that takes a Redis command, and none returns the value stored under a key. Do not look for a way to run `GET`, `KEYS`, `CONFIG`, `MONITOR` or any write. If a question needs one of those, say what an operator would have to run.

## Which instance

More than one instance can be connected, and a role or team may be allowed one and not another.

- `redis_list_instances()` lists the instances this user may read, with each name and id (`host:port`). It makes no call to Redis.
- Every other tool takes `instance` (the name or the id). It is optional only when a single instance is connected; with several, a call without it returns `code: INSTANCE_REQUIRED` and the names.
- Match the instance to the failing service by its name, or by the endpoint in the service's configuration or in the alert. Say which instance a finding came from.

## Inside and outside together

The cloud sees the resource; these tools see what Redis itself reports. Use both.

- AWS: `aws elasticache describe-replication-groups`, `describe-cache-clusters`, `describe-events`, `aws memorydb describe-clusters`, and CloudWatch (`AWS/ElastiCache`: `EngineCPUUtilization`, `DatabaseMemoryUsagePercentage`, `Evictions`, `CurrConnections`, `ReplicationLag`, `SwapUsage`) give history, failovers, maintenance and node size. `redis_overview` gives the state right now.
- Azure: `az redis show` / `az redisenterprise show`, and Azure Monitor metrics (`usedmemorypercentage`, `serverLoad`, `connectedclients`, `evictedkeys`, `cacheLatency`).
- A metric says when it started. `redis_slowlog`, `redis_clients` and `redis_scan_keys` say what is causing it.

## When Redis is slow, full or refusing connections

1. `redis_overview(instance=...)` first. Read:
   - Everything under `stats` is a total since the server started (`uptime_in_seconds` ago), so a number above 0 may be weeks old. `stats_increase` is how much each total grew during the one second this read waited: that is what is happening now. Call a total a current problem only when its increase is above 0, or when a cloud metric shows it rising during the incident. An increase of 0 with a large total means it happened earlier: say so.
   - `memory.used_percent_of_maxmemory` and `memory.maxmemory_policy`. Near 100% with `noeviction`: writes fail with OOM errors. Near 100% with an eviction policy: `stats_increase.evicted_keys` is above 0 and cache misses follow.
   - `memory.mem_fragmentation_ratio` far above 1.5: memory is held but not used by data. Below 1: the instance is swapping.
   - `clients.connected_clients` against `clients.maxclients`. `stats_increase.rejected_connections` above 0: the connection limit is being hit now. `stats.rejected_connections` above 0 alone: it was hit at some time since the server started.
   - `clients.blocked_clients`: clients waiting on a blocking command.
   - `stats.hit_rate_percent`: a drop means keys are expiring or being evicted before they are read.
   - `replication.master_link_status` other than `up`, or a replica with a large `lag`: replication is broken or behind.
   - `persistence.rdb_last_bgsave_status` or `aof_last_write_status` not `ok`: the instance cannot save.
   - `latency_spikes`: events Redis recorded itself, in milliseconds. Empty unless latency monitoring is on.
2. `redis_slowlog(instance=...)` when commands are slow. Redis runs one command at a time, so one slow command delays every client. Look for `KEYS`, a large `LRANGE`, `SMEMBERS`, `HGETALL`, `SORT`, `DEL` of a big key, or a script. `client` and `client_name` say who sent it. `at` is a Unix time: compare it with the incident's start.
3. `redis_clients(instance=...)` when connections are the question: which source address or client name holds most of them, which have a large output buffer (a slow consumer or a subscriber that does not read), and which have been idle longest (a connection leak).
4. `redis_scan_keys(instance=..., pattern='prefix:*')` when memory is the question: the largest keys among those one call looks at, with type, time to live, bytes and length. A key with `expires_in_seconds: null` never expires. One call looks at about 50,000 keys, whatever the pattern, weighs each and shows the largest. Compare that with `keys_in_database`: when the result has `next_cursor`, the rest has not been looked at, so keep calling with `cursor=<next_cursor>` (same instance, node, db and pattern) until there is none before naming the largest key, or saying a key or prefix does not exist. To find what fills the memory, use pattern `*`.

## Clusters

When `redis_overview` returns `cluster.nodes`, every other number in that result describes one node (`this_node`). Memory, the slow log, clients and keys are per node.

- Pass `node=<address>` exactly as listed under `cluster.nodes` to read another node. Read each primary before saying the whole cluster is healthy.
- A node with `failing: true` or `link` other than `connected` is the first thing to report.
- `redis_scan_keys` on a cluster sees the keys of one node only.
- Without `node`, the endpoint picks the node and can pick another on the next call. Every result names the node it came from under `cluster_node`; pass `node` on each call so the slow log, clients and keys you compare are from the same node.

## Reading the results

- `code: PERMISSION` names a command this login may not run. That tool is unavailable on this instance until an admin widens the login; the other tools still work. Do not retry it.
- `code: NETWORK` or `TIMEOUT`: Aurora could not reach the instance. That is a finding about the path from Aurora, not proof the instance is down. Check the cloud metrics before saying so.
- Key names can carry identifiers such as a user or session id. Quote only the names that matter to the finding.
- Sizes are in bytes and durations in the unit the field names.
