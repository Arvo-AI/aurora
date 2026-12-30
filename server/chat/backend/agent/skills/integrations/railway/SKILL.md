---
name: railway
id: railway
description: "Railway alert integration — receives Railway deployment, monitor and volume webhook events, opens an Aurora incident for a crashed deployment or a triggered alert, and reads the service's deployments, logs and metrics from Railway's API when an access token is saved"
category: observability
connection_check:
  method: get_token_data
  provider_key: railway
  required_field: webhook_secret
tools:
  - railway_list_deployments
  - railway_get_logs
  - railway_get_metrics
  - railway_get_project
index: "Railway — alerts by webhook; read-only deployments, logs and metrics tools when an access token is saved"
rca_priority: 30
allowed-tools: railway_list_deployments, railway_get_logs, railway_get_metrics, railway_get_project
metadata:
  author: aurora
  version: "1.3"
---

# Railway Integration

## Overview

Aurora receives Railway project webhooks. A crashed deployment, a monitor alert
(CPU, memory) or a volume alert opens an incident. If a member also saved a
Railway access token, four read-only tools look inside Railway:
`railway_list_deployments`, `railway_get_logs`, `railway_get_metrics` and
`railway_get_project`. Alerts arrive with or without a token.

## Instructions

- The alert names the project, environment, service and deployment. Read any
  field of the original event with `get_alert_field` (for example `details`,
  `resource.project.id`, `resource.environment.id`, `resource.service.id`,
  `resource.deployment.id`, `details.commitHash`).
- The tools take **ids, not names**. Use the ids from the alert. When one is
  missing, `railway_get_project(project_id=...)` lists the project's services and
  environments with their ids.

  | Tool | What it reads |
  |---|---|
  | `railway_list_deployments(service_id, environment_id, limit)` | Recent deployments of the service, newest first: id, status, time, branch, commit |
  | `railway_get_logs(deployment_id, kind='deploy')` | What that deployment printed while running |
  | `railway_get_logs(deployment_id, kind='build')` | Its build log |
  | `railway_get_logs(deployment_id, kind='events')` | The steps it went through (build, deploy, health check) and the error of a step that failed |
  | `railway_get_logs(deployment_id, kind='http', filter='@httpStatus:500')` | Request records: path, status, duration |
  | `railway_get_metrics(service_id, environment_id, hours)` | CPU and memory with their limits (and network or disk on request): minimum, maximum and when, average, latest, points over time |
  | `railway_get_project(project_id)` | The project's services and environments |

- Logs belong to a deployment. For a crash, read the deployment id from the alert.
  For a service's current logs, list its deployments and read the newest one with
  status `SUCCESS` that is not `stopped`: the newest deployment may have failed to
  build while an older one still serves. Narrow logs with `filter` (`@level:error`, `"timeout"`),
  and for `deploy` and `build` logs with `start` and `end` (ISO 8601 times). The
  newest lines are returned, 500 at most.
- There is no Railway CLI: never call `cloud_exec` with provider `railway`.
- If the `railway_*` tools are not in your tool list, no access token is saved
  or it could not be read. Say in the report that Railway's logs, deployments
  and metrics were not checked for that reason, and that a member who can edit
  connectors can add or check one on the Railway connector page. Then carry on with the alert's fields and
  the other connected tools.
- A saved **project token** reads one environment of one project. When a tool
  answers that Railway refused the request and names the project the token
  reaches, the alert is from somewhere else: say so in the report and carry on
  without Railway. Do not retry.
- There is no tool for Railway variables, and none that deploys, restarts or
  changes anything. Do not look for one.
- A deployment event carries the branch and commit that were deployed. If the
  repository is connected, read that commit first.

## RCA Investigation Workflow (read-only)

With an access token, in this order:

1. **The deployment that crashed, and the ones before it.**
   `railway_list_deployments(service_id, environment_id)`: when did the service
   last deploy successfully, and what changed in the deployment named by the alert
   (commit, branch, who)? A deployment minutes before the alert is the first suspect.
2. **Its logs.** `railway_get_logs(deployment_id)` for what the service printed
   before it died (an exception, an out-of-memory kill, a failed start command, a
   missing variable), then `filter='@level:error'` and a `start`/`end` window
   around the alert. If the deployment never started, read `kind='events'` for the
   step that failed and `kind='build'` for the build log.
3. **Resources.** For a crash with no clear error, and for every monitor or volume
   alert: `railway_get_metrics(service_id, environment_id, hours=3)` to see whether
   memory or CPU climbed to its limit, and when it started. For a volume alert ask
   for `measurements=['DISK_USAGE_GB']`. `railway_get_metrics(project_id=...)`
   shows the project as a whole.
4. **Requests.** `railway_get_logs(deployment_id, kind='http', filter='@httpStatus:500')`
   for which routes fail.

Without an access token: read the alert's fields, the deployed commit and recent
changes in the service's repository, and the service's dependencies with the
connected cloud and observability tools, and state in the report that Railway
itself could not be checked.

What the plan keeps limits what the tools return: logs are kept for 3 days on
Free, 7 days on Trial and Hobby, 30 days on Pro and up to 90 days on Enterprise.
When a tool returns nothing for the alert's time, say that in the report (what
could not be read, and why) and carry on. Do not treat an empty answer as "no
errors".

The agent never deploys, redeploys, restarts, rolls back, scales or changes a
Railway service, its variables or its settings.

## Event Mapping

| Railway event | Aurora behaviour |
|---|---|
| Deployment crashed | Opens an incident and starts the investigation |
| Deployment failed (build or deploy did not complete) | Recorded only: what was running still is |
| Deployment succeeded | Resolves open deployment incidents for the same service and environment |
| Monitor or volume alert triggered | Opens an incident |
| Monitor or volume alert resolved | Resolves the incident its trigger opened |
| Railway's Test Webhook sample | Recorded only |
| Any event in a pull-request environment | Recorded only |
