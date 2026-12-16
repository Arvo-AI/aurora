---
name: railway
id: railway
description: "Railway alert integration — receives Railway deployment, monitor and volume webhook events and opens an Aurora incident for a crashed deployment or a triggered alert"
category: observability
connection_check:
  method: get_token_data
  provider_key: railway
  required_field: webhook_secret
tools: []
index: "Railway — alert ingestion by webhook only, no Railway API or CLI tools"
rca_priority: 30
allowed-tools: ""
metadata:
  author: aurora
  version: "1.0"
---

# Railway Integration

## Overview

Aurora receives Railway project webhooks. A crashed deployment, a monitor alert
(CPU, memory) or a volume alert opens an incident. This integration only
delivers alerts: Aurora holds no Railway API token and has no Railway tools.

## Instructions

- There is no `railway` provider for `cloud_exec`. Do NOT call `cloud_exec('railway', ...)`
  and do not run the `railway` CLI.
- The alert names the project, environment, service and deployment. Read any
  field of the original event with `get_alert_field` (for example `details`,
  `resource.service.name`, `details.commitHash`).
- A deployment event carries the branch and commit that were deployed. If the
  repository is connected, read that commit first.

## RCA Investigation Workflow (read-only)

During RCA the agent may:
- Read the alert's fields with `get_alert_field`
- Read the deployed commit and recent changes in the service's repository
- Investigate the service's dependencies with the connected cloud and observability tools

The agent must never redeploy, restart, roll back or change a Railway service during RCA.

## Event Mapping

| Railway event | Aurora behaviour |
|---|---|
| Deployment crashed | Opens an incident and starts the investigation |
| Deployment failed (build or deploy did not complete) | Recorded only: what was running still is |
| Deployment succeeded | Resolves open deployment incidents for the same service and environment |
| Monitor or volume alert | Opens an incident; stays open until resolved in Aurora |
| Any event in a pull-request environment | Recorded only |
