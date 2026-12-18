---
name: oci
id: oci
description: "Oracle Cloud (OCI), read-only: OKE clusters and node pools, compute, Autonomous Database, load balancers, storage, monitoring, logging and audit via the oci CLI"
category: cloud_provider
connection_check:
  method: provider_in_preference
tools:
  - cloud_exec
index: "Oracle Cloud (OCI) — OKE clusters and node pools, compute, Autonomous Database, load balancers, monitoring, logging; read-only"
rca_priority: 10
allowed-tools: cloud_exec
metadata:
  author: aurora
  version: "1.0"
---

# Oracle Cloud (OCI) Integration

Pass each command below, without the `oci` prefix, as `cloud_exec('oci', 'iam region-subscription list')`. Credentials and the default region are preconfigured.

## Rules
- **Read-only in every mode.** Only list/get/summarize/search run; never attempt create, update, delete or an action. When a fix is needed, give the human the exact command and say you have not run it. There is no write mode.
- **Always refused, do not try:** `--auth`, `--profile`, `--config-file`, `--endpoint`, `--debug`; anything returning a credential (vault secrets, auth tokens, API keys, database wallets, Windows initial credentials, Terraform state); downloading object contents; `--file PATH` (use `--file -` to print).
- **One plain command per call.** It is not a shell line: no `;`, `&&`, `>` or `$(...)`, and nothing is expanded, so write OCIDs and regions literally. After `|` only `grep`, `head`, `tail`, `sort`, `uniq`, `wc` (no `jq`, `awk`, `sed`).
- **Compartments.** Almost every list needs `--compartment-id`. Use the literal OCIDs from your Oracle Cloud context. Resources usually live in child compartments, not the tenancy root.
- **Regions.** Commands run in the default region unless you pass `--region <id>`. For "everywhere" questions, loop over the subscribed regions in context (Latin American ids start `sa-` or `mx-`). A region the tenancy is not subscribed to answers `NotAuthenticated`.
- **`(no results)` means an empty list.** A wrong compartment or region also returns nothing.
- **`NotAuthorizedOrNotFound` (404)** means the resource does not exist OR Aurora's OCI user lacks permission; Oracle does not say which. Do not retry; state both and suggest a statement for that resource type only, e.g. `Allow group aurora-readonly to read RESOURCE-TYPE in compartment NAME` (capitals; chat hides `<…>`). Never suggest `all-resources`.
- **Pagination.** Only the first page returns without `--all`; use `--limit N` for a sample.
- **Other services are refused.** A refusal naming the service is final; say it is outside this connector.
- **`[removed by Aurora]`** marks a secret hidden on purpose (passwords, tokens, keys, function `config`, instance `metadata`, environment variables). Say it is set but hidden.
- **Keep output small** with `--query '<JMESPath>'`, single-quoted. Output is always JSON (`--output table` is ignored). Results are under `data`; fields are kebab-case, so double-quote them: `data[].{name:"display-name",state:"lifecycle-state"}`. Filter with `` data[?"lifecycle-state"==`RUNNING`] ``.
- **A timeout usually means throttling:** narrow the query.
- **Times** are RFC 3339 UTC (`2026-12-16T10:00:00Z`).
- **With other clouds connected,** always pass `'oci'` as the provider.

## Layout
```
iam region-subscription list
iam compartment list --compartment-id <TENANCY_OCID> --compartment-id-in-subtree true --include-root --all --query 'data[].{name:name,id:id}'
iam availability-domain list --compartment-id <TENANCY_OCID>
search resource structured-search --query-text "query all resources matching 'archive'" --region <REGION>
```
Structured search finds a resource by name across compartments, in one region.

## OKE (Kubernetes)
```
ce cluster list --compartment-id <COMPARTMENT_OCID>
ce cluster get --cluster-id <CLUSTER_OCID> --query 'data.{name:name,endpoints:endpoints,cfg:"endpoint-config"}'
ce node-pool list --compartment-id <COMPARTMENT_OCID> --cluster-id <CLUSTER_OCID> --all
ce node-pool get --node-pool-id <NODE_POOL_OCID> --query 'data.nodes[].{name:name,s:"lifecycle-state",d:"lifecycle-details",err:"node-error"}'
```
- This connector does not run `kubectl` or `helm`, and `create-kubeconfig` is refused. For pods, events and logs use the Aurora kubectl agent (`load_skill('kubectl_onprem')`) when it is installed in that cluster; otherwise say pod-level data is unavailable and report what the node pools show.
- Monitoring namespace `oci_oke` has node state and condition, unschedulable pods and API server request counts; node CPU and memory are in `oci_computeagent` (below). Pod CPU and memory are not in Monitoring.

## Compute
```
compute instance list --compartment-id <COMPARTMENT_OCID> --all --query 'data[].{n:"display-name",s:"lifecycle-state",shape:shape,id:id}'
```

## Autonomous Database (control plane and metrics only; no SQL access)
```
db autonomous-database list --compartment-id <COMPARTMENT_OCID> --query 'data[].{n:"display-name",s:"lifecycle-state",ecpu:"compute-count",autoscale:"is-auto-scaling-enabled",tb:"data-storage-size-in-tbs",usedTb:"actual-used-data-storage-size-in-tbs",id:id}'
db autonomous-database get --autonomous-database-id <ADB_OCID>
db autonomous-database-backup list --autonomous-database-id <ADB_OCID> --limit 5
```
Metrics: namespace `oci_autonomous_database`, e.g. `CpuUtilization`, `StorageUtilization`, `Sessions`, `FailedConnections`.

## Load balancers and traffic
```
lb load-balancer list --compartment-id <COMPARTMENT_OCID> --all --query 'data[].{n:"display-name",id:id}'
lb load-balancer-health get --load-balancer-id <LB_OCID>
lb backend-set-health get --load-balancer-id <LB_OCID> --backend-set-name <BACKEND_SET>
dns steering-policy list --compartment-id <COMPARTMENT_OCID>
```
- Request rate, latency and 5xx: Monitoring namespace `oci_lbaas`; list its metric names first (below).
- Who is calling from where: load balancer access logs (Logging search), only if access logging is enabled. Control-plane callers and IPs are in Audit.
- Rerouting to another region is a human decision: run the same checks there with `--region`, then recommend the change (e.g. to the DNS steering policy) unrun.

## Storage usage
- Object Storage: `os bucket list --compartment-id <COMPARTMENT_OCID> --all`, then `os bucket get --bucket-name <BUCKET> --fields approximateSize` (approximate bytes; `storage-tier` shows Archive or Standard). Buckets have no capacity limit: report size used, not space left.
- File Storage: `fs file-system list --compartment-id <COMPARTMENT_OCID> --availability-domain <AD>`; `metered-bytes` is bytes used, snapshots included.
- Block volumes: `bv volume list --compartment-id <COMPARTMENT_OCID>` gives provisioned `size-in-gbs` only; OCI cannot see free space inside a filesystem.
- Autonomous Database: used against allocated TB (list above), or the `StorageUtilization` metric.
- "Archive zone" may be a compartment, an Archive-tier bucket or a file system: find it first (compartment list, structured search) in the right region.

## Monitoring
```
monitoring metric list --compartment-id <COMPARTMENT_OCID> --group-by '["namespace"]' --all
monitoring metric list --compartment-id <COMPARTMENT_OCID> --namespace oci_lbaas --group-by '["name"]' --all
monitoring metric-data summarize-metrics-data --compartment-id <COMPARTMENT_OCID> --namespace oci_computeagent --query-text 'CpuUtilization[5m].mean()' --start-time 2026-12-16T09:00:00Z --end-time 2026-12-16T10:00:00Z
monitoring alarm-status list-alarms-status --compartment-id <TENANCY_OCID> --compartment-id-in-subtree true --status FIRING --all
```
- List namespaces and metric names before querying; do not guess. Common: `oci_computeagent`, `oci_oke`, `oci_lbaas`, `oci_autonomous_database`.
- MQL: `Metric[interval]{dimension = "value"}.groupBy(dimension).statistic()`, statistics `mean`, `max`, `min`, `sum`, `count`, `rate`, `percentile(0.9)`. Without times the window is the last 3 hours.
- `--compartment-id-in-subtree true` needs the tenancy OCID and tenancy-level permission; otherwise query each compartment.

## Logging search
```
logging-search search-logs --time-start 2026-12-16T09:00:00Z --time-end 2026-12-16T10:00:00Z --limit 50 --search-query "search \"<COMPARTMENT_OCID>\" | where logContent = '*error*' | sort by datetime desc"
```
- Scope: `"<compartment>"`, `"<compartment>/<log group>"` or `"<compartment>/<log group>/<log>"`.
- Do not use `as` aliases, and avoid the bare words `exec` and `eval` in the query: an organisation deny rule matches them anywhere in a command.
- Logs exist only where logging is enabled: no results proves nothing.

## Audit (who changed what)
```
audit event list --compartment-id <COMPARTMENT_OCID> --start-time 2026-12-16T08:00:00Z --end-time 2026-12-16T10:00:00Z --all --query 'data[?data.request.action!=`GET`].{t:"event-time",e:data."event-name",r:data."resource-name",who:data.identity."principal-name",ip:data.identity."ip-address"}'
```
Audit is per compartment and region; keep the window short.
