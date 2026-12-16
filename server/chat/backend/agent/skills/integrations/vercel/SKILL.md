---
name: vercel
id: vercel
description: "Vercel alert integration — receives Vercel alerts by signed webhook and opens an Aurora incident for each"
category: observability
connection_check:
  method: get_token_data
  provider_key: vercel
  required_field: webhook_secret
tools: []
index: "Vercel — alert ingestion by webhook only, no Vercel API or CLI tools"
rca_priority: 30
allowed-tools: ""
metadata:
  author: aurora
  version: "1.0"
---

# Vercel Integration

## Overview

Aurora receives Vercel's `alerts.triggered` webhook events and opens an incident
for each. This integration only delivers alerts: Aurora holds no Vercel API
token and has no Vercel tools.

## Instructions

- There is no `vercel` provider for `cloud_exec`. Do NOT call `cloud_exec('vercel', ...)`
  and do not run the `vercel` CLI.
- The alert names the project, the team, the metric and alert type, and links to
  Vercel Observability. Read any field of the original event with
  `get_alert_field` (for example `payload.alerts`, `payload.links.observability`).
- Vercel deploys from a Git repository. If the repository is connected, recent
  commits and merges to the production branch are the first thing to check.
- A Vercel project usually calls other services. Follow the failing route to the
  backend it calls and investigate that with the connected cloud tools.

## RCA Investigation Workflow (read-only)

During RCA the agent may:
- Read the alert's fields with `get_alert_field`
- Read recent commits and pull requests of the project's repository
- Investigate the backends the project calls with the connected cloud and observability tools

The agent must never deploy, roll back, or change Vercel project settings during RCA.

## Alert State

Vercel sends no event when an alert ends. The incident stays open until someone
resolves it in Aurora. Say so if asked whether the alert has cleared: Aurora
cannot tell from Vercel.
