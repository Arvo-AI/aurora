"""Built-in Alert Scan action: Aurora sets up and quiets alerts by itself, where a monitor is an Action.

The current Monitoring's counterpart of the legacy Monitoring Coverage Scan. Its `enabled` is the one
switch for everything Aurora does to alerts that nobody asked for: making them, saying so in the
incidents channel, quieting them, and closing a Datadog incident when Datadog says it recovered.
A new org starts with it on. An org that was there before this action gets it off, until an admin
turns it on.
"""

from services.actions.coverage_scan_action import COVERAGE_MEMORY_TITLE
from services.actions.monitor_verdict import MUTED_BY, monitors_are_actions
from services.detection.deletions import MEMORY_TITLE as DELETED_MEMORY_TITLE

SYSTEM_KEY = "alert_scan"
NAME = "Alert Scan"

# New monitors per run. Each starts with a study on the main model, and one person may start
# 20 background runs in 5 minutes: more than this would hold up their own.
MAX_NEW_PER_RUN = 10

DEFAULT_ALERT_SCAN_INSTRUCTIONS = """# ALERT SCAN

Your goal: no blind spots. Every asset this organization runs should have something that
notices when it breaks. Find what nothing watches, and watch it with a monitor.
## STEP 1: LIST THE ASSETS
- read_memory(category='infrastructure', title='Infrastructure Context') for the map prediscovery wrote.
- If a service graph tool is available (list_services), use it too.
- For on-prem Kubernetes, call get_connected_clusters first and pass its cluster_id to
  on_prem_kubectl. The cluster's display name is not its id.
- For a connected laptop, call get_laptop_tools first: it lists the programs (aws, kubectl,
  gh) and the profiles and clusters in scope. Read through laptop_exec.
- Confirm against the live systems with read-only commands (cloud_exec, on_prem_kubectl,
  laptop_exec, the integration tools): services and deployments, databases, caches, queues, load balancers and
  endpoints, scheduled jobs, certificates, nodes.

## STEP 2: FIND WHAT ALREADY WATCHES EACH ONE
- The provider's own monitoring: query_datadog(resource_type='monitors'); CloudWatch alarms
  (cloud_exec('aws', 'cloudwatch describe-alarms ...')); GCP alert policies
  (cloud_exec('gcp', 'alpha monitoring policies list ...')); Azure metric alerts
  (cloud_exec('azure', 'monitor metrics alert list ...')); Grafana, Dynatrace, New Relic and
  other connected tools where they can list their rules.
- Aurora's own monitors: manage_alert(op='list').
- read_memory(category='infrastructure', title='%(deleted)s') when it exists: monitors people
  deleted. Do not make one of them again.
- read_memory(category='infrastructure', title='%(memory)s') for what the last scan found.

An alert covers a failure only if it can actually fire: it is not muted or disabled, it
watches a metric or log that still exists, and it notifies someone. A muted, broken or
unrouted alert is a blind spot.

## STEP 3: CLOSE THE GAPS
For each system nothing watches, call manage_alert(op='create') once: one monitor per system (a
service with its database and queue), never one per kind of failure. Aurora studies it and
writes the checks itself.
- asset: the bare service name exactly as incidents name it.
- watch: one plain sentence saying what must keep working for the people who use it.
Make at most %(max_new)d in this run: what customers use first (and the data stores under it), then
security (one per cloud account: databases, storage, networks or keys open to the public), then
internal tooling. List a system you cannot read in the memory entry instead.

## STEP 4: QUIET THE NOISE
From the monitors and alerts you listed, take each that keeps firing while nobody acts. Read what
its investigations found. Leave it alone if any firing showed production down, customers affected
or a serious security hole, or if you see in Slack or the ticket tool that someone works on it.
Otherwise call manage_alert(op='quiet') with what the reports showed as reason: it mutes the alert
for 7 days, and refuses when it fired too little or someone acted. Never quiet a security alert.
A Datadog mute lets nothing through, so Aurora must already watch that service: if quiet says so,
make the monitor now and leave the alert to the next scan.

## STEP 5: WRITE DOWN THE COVERAGE
Write or update the memory entry category='infrastructure', title='%(memory)s':
one line per system with what watches it (existing alert, Aurora monitor, or nothing), the monitors
made this run, the gaps left open and why, and what STEP 4 quieted. Use edit_memory/append_to_memory
when it exists. The next scan starts from it.
End with the message people are sent, in plain words, with none about modes or tools, and under 600 characters: which services now have
an alert, and what you quieted and why.

## RULES
- The local filesystem is Aurora's own code: never use terminal_exec to read local files.
- Never run a command that changes anything. Never open PRs.
- Write no memory entry other than '%(memory)s'. Do not save these instructions.
- Only describe infrastructure you actually found. If nothing is connected that you can read,
  write that in the memory entry and stop.""" % {
    "max_new": MAX_NEW_PER_RUN, "memory": COVERAGE_MEMORY_TITLE, "deleted": DELETED_MEMORY_TITLE,
}


def is_on(cur, org_id: str) -> bool:
    """Whether the org lets Aurora manage alerts by itself. *cur* already has the org set (row security)."""
    if not monitors_are_actions():
        return False
    cur.execute("SELECT 1 FROM actions WHERE org_id = %s AND system_key = %s AND enabled", (org_id, SYSTEM_KEY))
    return cur.fetchone() is not None


def marks_serious(cur, org_id: str, trigger_config: dict) -> bool:
    """Whether a run of this monitor says when a problem is serious: where Aurora mutes, or has muted this one."""
    return (trigger_config or {}).get(MUTED_BY) == "aurora" or is_on(cur, org_id)
