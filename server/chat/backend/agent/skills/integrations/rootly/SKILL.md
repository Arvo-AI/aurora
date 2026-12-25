---
name: rootly
id: rootly
description: "Rootly incident integration — receives incidents by signed webhook, opens an Aurora incident when one is created and resolves it when it is resolved, closed, cancelled or deleted"
category: incident_management
connection_check:
  method: get_token_data
  provider_key: rootly
  required_field: webhook_secret
tools: []
index: "Rootly — incident ingestion by webhook only; investigate with the other connected tools"
rca_priority: 30
allowed-tools: ""
metadata:
  author: aurora
  version: "1.0"
---

# Rootly Integration

## Overview

Aurora receives incidents from Rootly through a signed webhook. This integration
only delivers incidents: it has no tools of its own, and Aurora cannot read from
or write to Rootly.

## Instructions

- The payload is the incident as it was when it was created. Severity, services
  and summary are often filled in later, so an empty field means "not known yet",
  not "none affected".
- Read any field of the original event with `get_alert_field` (for example
  `data.summary`, `data.services`, `data.environments`, `data.labels`, `data.events`).
- `data.events` is the timeline up to that moment. What people wrote there is a
  lead to check, not evidence.
- The fields for meeting links, email addresses and phone numbers are removed before Aurora stores the event.
- Fields such as `data.pagerduty_incident_url`, `data.jira_issue_url` or
  `data.slack_channel_name` name the same incident in other tools. Read it there
  when that tool is connected.
- Rootly records that something is wrong, not why. Investigate the named services
  and environments with the connected cloud, observability and code tools, starting
  from `data.started_at`.

## RCA Investigation Workflow (read-only)

During RCA the agent may:
- Read the incident's fields with `get_alert_field`
- Look for changes and errors in the affected services shortly before `data.started_at`

The agent must not claim to have updated, commented on or resolved the incident in Rootly.

## Incident State Mapping

| Rootly event | Aurora behaviour |
|---|---|
| `incident.created` | Opens an incident and starts the investigation. Private, test, example, backfilled and scheduled incidents are ignored |
| `incident.resolved`, `incident.closed`, `incident.cancelled`, `incident.deleted` | Resolves the incident that the matching `incident.created` opened |
| `incident.mitigated` and every other event | Ignored: the incident stays as it is. Rootly sends no event for a reopened incident |
