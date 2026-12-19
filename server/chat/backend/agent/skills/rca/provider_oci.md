---
id: provider_oci
name: Oracle Cloud RCA Investigation
category: rca_provider
connection_check:
  method: provider_in_preference
index: "Oracle Cloud (OCI)/OKE investigation commands"
rca_priority: 5
metadata:
  author: aurora
  version: "1.0"
---

## Oracle Cloud (OCI)/OKE Investigation

Read-only: never run create/update/delete/action commands; write any fix as a command for a human. Use the tenancy, compartment and region values from your Oracle Cloud context and add `--region <id>` outside the default region. One plain command per call: no `;` or `>`, and only `grep`/`head`/`tail`/`sort`/`uniq`/`wc` after `|` (shape JSON with `--query`). Empty output means nothing in that compartment or region; `NotAuthorizedOrNotFound` means missing or not permitted, so do not retry.
- Firing alarms: `cloud_exec('oci', 'monitoring alarm-status list-alarms-status --compartment-id TENANCY_OCID --compartment-id-in-subtree true --status FIRING --all')`
  - If refused (needs tenancy-level permission): `cloud_exec('oci', 'monitoring alarm-status list-alarms-status --compartment-id COMPARTMENT_OCID --status FIRING --all')` with the default compartment OCID
- Cluster: `cloud_exec('oci', 'ce cluster list --compartment-id COMPARTMENT_OCID')`, then `cloud_exec('oci', 'ce cluster get --cluster-id CLUSTER_OCID')`
- Node pools and nodes: `cloud_exec('oci', 'ce node-pool list --compartment-id COMPARTMENT_OCID --cluster-id CLUSTER_OCID')`, then `cloud_exec('oci', 'ce node-pool get --node-pool-id NODE_POOL_OCID')` (check each node's `lifecycle-state` and `node-error`)
- Pods, events and logs: this connector does not run kubectl. Use `on_prem_kubectl` if the Aurora agent runs in that cluster; otherwise report node state and the `oci_oke` metrics
- Load balancer health: `cloud_exec('oci', 'lb load-balancer-health get --load-balancer-id LB_OCID')`
- Database state: `cloud_exec('oci', 'db autonomous-database get --autonomous-database-id ADB_OCID')`
- Database metrics: `cloud_exec('oci', "monitoring metric-data summarize-metrics-data --compartment-id COMPARTMENT_OCID --namespace oci_autonomous_database --query-text 'CpuUtilization[5m].max()'")`
- Recent changes: `cloud_exec('oci', 'audit event list --compartment-id COMPARTMENT_OCID --start-time START_UTC --end-time END_UTC')` (RFC 3339 UTC with seconds `00`, e.g. `2026-12-16T09:30:00Z`)
- If one region is unhealthy, run the same checks in another subscribed region before recommending a reroute.
- **ALWAYS use `cloud_exec('oci', ...)` for Oracle Cloud commands**
