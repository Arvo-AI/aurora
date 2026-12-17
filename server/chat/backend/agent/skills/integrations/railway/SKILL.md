---
name: railway
id: railway
description: "Railway alert integration — receives Railway deployment, monitor and volume webhook events, opens an Aurora incident for a crashed deployment or a triggered alert, and reads the service's logs, deployments and metrics with the Railway CLI when an access token is saved"
category: observability
connection_check:
  method: get_token_data
  provider_key: railway
  required_field: webhook_secret
tools: []
index: "Railway — alerts by webhook; read-only Railway CLI through cloud_exec('railway', ...) when an access token is saved"
rca_priority: 30
allowed-tools: ""
metadata:
  author: aurora
  version: "1.1"
---

# Railway Integration

## Overview

Aurora receives Railway project webhooks. A crashed deployment, a monitor alert
(CPU, memory) or a volume alert opens an incident. If an admin also saved a
Railway access token, you can look inside Railway with the Railway CLI:
`cloud_exec('railway', '<command>')`. Alerts arrive with or without a token.

## Instructions

- The alert names the project, environment, service and deployment. Read any
  field of the original event with `get_alert_field` (for example `details`,
  `resource.project.id`, `resource.environment.name`, `resource.service.name`,
  `resource.deployment.id`, `details.commitHash`).
- Run the CLI only through `cloud_exec` with provider `railway`. Aurora runs these
  reads and refuses every other `railway` command, in every mode:

  | Command | What it reads |
  |---|---|
  | `railway deployment list -s <service> --limit 20 --json` | Recent deployments of the service: status, time, commit |
  | `railway logs -s <service> --lines 200 --json` | Runtime logs of the latest successful deployment |
  | `railway logs <deployment id> -s <service> --lines 200 --json` | Runtime logs of one deployment, such as the one that crashed |
  | `railway logs --build <deployment id> -s <service> --lines 300` | That deployment's build log |
  | `railway logs --http -s <service> --status '>=500' --lines 100 --json` | HTTP request records: path, status, duration |
  | `railway logs --network` / `--dns` `-s <service> --lines 100 --json` | Network flows and DNS lookups (dropped connections, failed lookups) |
  | `railway metrics -s <service> --since 3h --json` | CPU, memory, network, disk and HTTP metrics; `--raw` for the points over time |
  | `railway metrics --all --json` | The same, summarised for every service in the project |
  | `railway status --json` | The project: its services, their latest deployments and settings |
  | `railway service status -s <service> --json` | One service's current deployment |
  | `railway service list --json` | The project's services |
  | `railway list --json` | The projects the token reaches (account or workspace token only) |

- Each call is one command: no pipes, `&&` or redirects. Filter with the CLI's own
  options instead: `--filter '@level:error'`, `--filter '"timeout"'`, `--since 2h`,
  `--until 1h`, `--lines` (5000 at most), and for `--http` logs `--status`, `--method`,
  `--path`. Always pass `--lines` (or `--since`) to `logs`.
- Write every option as its own word (`-s api`, `--lines 200`, `--json`). Joined
  short options (`-sapi`, `-db`) are refused.
- Name the target with options, from the alert's fields. A saved **project token**
  already is one project and environment: pass only `-s <service>`. A saved
  **account or workspace token** is not: add `-p <project id> -e <environment name>`
  (both, from `resource.project.id` and `resource.environment.name`); `cloud_exec`
  tells you when they are needed and missing. If a command with only `-s` answers
  that the service was not found, or "Unauthorized", the saved project token
  belongs to another project or environment than the alert: say so in the report
  and carry on without Railway.
- `railway variables`, `railway run`, `railway shell` and `railway connect` return
  secrets and are refused. Do not ask for them.
- If `cloud_exec` answers that no Railway access token is saved, do not retry. Say
  in the report that Aurora could not look inside Railway (logs, deployments and
  metrics were not checked) and carry on with the alert's fields and the other
  connected tools.
- A deployment event carries the branch and commit that were deployed. If the
  repository is connected, read that commit first.

## RCA Investigation Workflow (read-only)

With an access token, in this order:

1. **The deployment that crashed, and the ones before it.**
   `railway deployment list -s <service> --limit 20 --json`: when did the service
   last deploy successfully, and what changed in the deployment named by the alert
   (commit, branch, who)? A deployment minutes before the alert is the first suspect.
2. **Its logs.** `railway logs <deployment id> -s <service> --lines 200 --json` for
   what the service printed before it died (an exception, an out-of-memory kill, a
   failed start command, a missing variable), then `--filter '@level:error'` and a
   `--since`/`--until` window around the alert. If the deployment never started,
   read `railway logs --build <deployment id>`.
3. **Resources.** For a crash with no clear error, and for every monitor or volume
   alert: `railway metrics -s <service> --since 3h --json` (add `--raw --memory` or
   `--raw --cpu` for the points over time) to see whether memory, CPU or disk
   climbed to a limit, and when it started. `railway metrics --all --json` shows
   whether one service or the whole project is affected.
4. **Requests.** `railway logs --http -s <service> --status '>=500' --lines 100 --json`
   for which routes fail, and since when.

Without an access token: read the alert's fields, the deployed commit and recent
changes in the service's repository, and the service's dependencies with the
connected cloud and observability tools, and state in the report that Railway
itself could not be checked.

What the plan keeps limits what these commands return: logs are kept for 3 days
on Free, 7 days on Trial and Hobby, 30 days on Pro and up to 90 days on
Enterprise. When a command returns nothing for the alert's time, say that in the
report (what could not be read, and why) and carry on. Do not treat an empty
answer as "no errors".

The agent never deploys, redeploys, restarts, rolls back, scales or changes a
Railway service, its variables or its settings. Aurora refuses those commands.

## Event Mapping

| Railway event | Aurora behaviour |
|---|---|
| Deployment crashed | Opens an incident and starts the investigation |
| Deployment failed (build or deploy did not complete) | Recorded only: what was running still is |
| Deployment succeeded | Resolves open deployment incidents for the same service and environment |
| Monitor or volume alert | Opens an incident; stays open until resolved in Aurora |
| Any event in a pull-request environment | Recorded only |
