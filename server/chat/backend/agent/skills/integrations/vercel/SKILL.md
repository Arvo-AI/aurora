---
name: vercel
id: vercel
description: "Vercel alert integration — receives Vercel alerts by signed webhook, opens an Aurora incident for each, and reads the project's logs, deployments and metrics with the Vercel CLI when an access token is saved"
category: observability
connection_check:
  method: get_token_data
  provider_key: vercel
  required_field: webhook_secret
tools: []
index: "Vercel — alerts by webhook; read-only Vercel CLI through cloud_exec('vercel', ...) when an access token is saved"
rca_priority: 30
allowed-tools: ""
metadata:
  author: aurora
  version: "1.0"
---

# Vercel Integration

## Overview

Aurora receives Vercel's `alerts.triggered` webhook events and opens an incident
for each. If an admin also saved a Vercel access token, you can look inside
Vercel with the Vercel CLI: `cloud_exec('vercel', '<command>')`. Alerts arrive
with or without a token.

## Instructions

- The alert names the project, the team, the metric and alert type, and links to
  Vercel Observability. Read any field of the original event with
  `get_alert_field` (for example `payload.alerts`, `payload.links.observability`).
- Run the CLI only through `cloud_exec` with provider `vercel`. Aurora runs these
  reads and refuses every other `vercel` command, in every mode:

  | Command | What it reads |
  |---|---|
  | `vercel list <project> --prod --json` | Recent production deployments, newest first |
  | `vercel inspect <deployment id or url> --json` | One deployment: state, commit, creator, times |
  | `vercel inspect <deployment id or url> --logs` | That deployment's build log |
  | `vercel logs --project <project> --since 1h --json` | Runtime logs (function and middleware output) |
  | `vercel logs requests --project <project> --since 1h --json` | Request records: path, status, region, cache |
  | `vercel logs function-invocations --project <project> --since 1h --json` | Function invocations: duration, memory, error code |
  | `vercel metrics <metric> --project <project> --since 3h --json` | A metric over time, for example `vercel.request.count` |
  | `vercel metrics schema --json` | The metrics that exist and their dimensions |
  | `vercel alerts --project <project> --json` | Recent alert groups |
  | `vercel alerts inspect <group id> --json` | One alert group |

- Each call is one command: no pipes, `&&` or redirects. Filter with the CLI's own
  options instead, such as `--query 'level:error'`, `--query 'httpStatus >= 500'`,
  `--deployment <id>`, `--environment production`, `--limit`, `--since`, `--until`,
  and `--group-by` for metrics.
- Use the project name from the alert. The saved team is added for you; pass
  `--scope <team>` only to name a different one.
- If `cloud_exec` answers that no Vercel access token is saved, do not retry. Say
  in the report that Aurora could not look inside Vercel (logs, deployments and
  metrics were not checked) and carry on with the alert's fields and the other
  connected tools.
- Vercel deploys from a Git repository. If the repository is connected, read the
  commits and merges behind the deployment that was live when the alert fired.
- A Vercel project usually calls other services. Follow the failing route to the
  backend it calls and investigate that with the connected cloud tools.

## RCA Investigation Workflow (read-only)

With an access token, in this order:

1. **Deployments just before the alert.** `vercel list <project> --prod --json`,
   then `vercel inspect` on the deployment that went live closest before the
   alert started. A deployment minutes before the alert is the first suspect:
   note its commit and who created it.
2. **Errors and logs.** `vercel logs --project <project> --query 'level:error' --since 1h --json`
   for what the code reported, and `vercel logs requests ... --query 'httpStatus >= 500'`
   for which routes and regions fail. Set `--since` and `--until` around the alert's start.
3. **The metric that fired.** `vercel metrics <metric> --project <project> --since 3h --json`
   for the metric named in the alert, to see when it started and whether it follows a
   deployment. `vercel metrics schema <metric> --json` lists the dimensions it can be
   split by with `--group-by`.

Without an access token: read the alert's fields, the repository's recent commits
and the backends the project calls, and state in the report that Vercel itself
could not be checked.

What the plan keeps limits what these commands return. Runtime logs are kept for
1 hour on Hobby, 1 day on Pro and 3 days on Enterprise (30 days with Observability
Plus), and most metrics need Observability Plus. When a command returns nothing
for the alert's time, or says the plan does not include it, say that in the
report (what could not be read, and why) and carry on with the rest. Do not treat
an empty answer as "no errors".

The agent never deploys, rolls back, promotes, changes environment variables or
project settings, or acknowledges or mutes alerts. Aurora refuses those commands.

## Alert State

Vercel sends no event when an alert ends. The incident stays open until someone
resolves it in Aurora. Say so if asked whether the alert has cleared: Aurora
cannot tell from the webhook.
