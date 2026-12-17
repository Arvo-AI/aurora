---
name: gcpmonitoring
id: gcpmonitoring
description: "Google Cloud Monitoring alert integration — receives alerting-policy incidents by webhook, opens an Aurora incident when one opens and resolves it when it closes"
category: observability
connection_check:
  method: get_token_data
  provider_key: gcpmonitoring
  required_field: webhook_secret
tools: []
index: "Google Cloud Monitoring — alert ingestion by webhook only; investigate with the GCP provider tools"
rca_priority: 30
allowed-tools: ""
metadata:
  author: aurora
  version: "1.0"
---

# Google Cloud Monitoring Integration

## Overview

Aurora receives alerting-policy incidents from Google Cloud Monitoring through a
webhook notification channel. This integration only delivers alerts: it has no
tools of its own.

## Instructions

- There is no `gcpmonitoring` provider for `cloud_exec`. Do NOT call `cloud_exec('gcpmonitoring', ...)`.
- The alert names its project (`scoping_project_id`), the alerting policy, the
  condition, the observed value and threshold, and the monitored resource with
  its labels. Read any field of the original notification with `get_alert_field`
  (for example `incident.resource.labels`, `incident.condition`, `incident.metric`).
- If GCP is connected, investigate the named resource with `cloud_exec('gcp', ...)`
  in the alert's project.
- If GCP is not connected, the alert is all there is from Google Cloud. Say in the
  report's summary, in plain words, that Google Cloud itself was not checked because
  the Google Cloud connector is not connected (not only in the list of what was
  ruled out), and carry on with the other connected tools. A cause that rests on
  the alert alone is a hypothesis: word it as one.

## RCA Investigation Workflow (read-only)

During RCA the agent may:
- Read the alert's fields with `get_alert_field`
- Read what the policy measured from the alert itself: `incident.observed_value`,
  `incident.threshold_value` and `incident.metric` (`gcloud` has no command that reads time series)
- Describe the monitored resource and read its logs around the time the alert fired
- List alerting policies: `gcloud alpha monitoring policies list`

The agent must never create, edit, silence or delete alerting policies or
notification channels during RCA.

## Alert State Mapping

| Cloud Monitoring state | Aurora behaviour |
|---|---|
| open | Opens an incident and starts the investigation |
| closed | Resolves the incident that the matching `open` created, at the time Cloud Monitoring reports |
