---
name: ocimonitoring
id: ocimonitoring
description: "Oracle Cloud Monitoring alert integration — receives Monitoring alarms and Events by a Notifications subscription, opens an Aurora incident when an alarm fires and resolves it when the alarm returns to OK"
category: observability
connection_check:
  method: get_token_data
  provider_key: ocimonitoring
  required_field: webhook_secret
tools: []
index: "Oracle Cloud Monitoring — alarm and event ingestion only; investigate with cloud_exec('oci', ...)"
rca_priority: 30
allowed-tools: ""
metadata:
  author: aurora
  version: "1.0"
---

# Oracle Cloud Monitoring Integration

## Overview

Aurora receives Oracle Cloud Monitoring alarms and Events service events through
an Oracle Notifications topic. This integration only delivers alerts: it has no
tools of its own.

## Instructions

- There is no `ocimonitoring` provider for `cloud_exec`. Do NOT call `cloud_exec('ocimonitoring', ...)`.
- An alarm names its metric namespace and query (`alarmMetaData[0].namespace`,
  `alarmMetaData[0].query`), the values that broke the rule (`metricValues`), the
  metric's dimensions, and the alarm's OCID. Read any field of the original
  message with `get_alert_field` (for example `alarmMetaData`, `body`, `type`).
- Start from the alarm's own query: if Oracle Cloud is connected, read the same
  metric around the time it fired with `cloud_exec('oci', "monitoring metric-data
  summarize-metrics-data --compartment-id <OCID> --namespace <namespace>
  --query-text '<query without its threshold>' --start-time <t> --end-time <t>")`,
  then the resource the dimensions name.
- An event names its type (`eventType`), compartment, resource and details
  (`data.additionalDetails`); read that resource the same way.
- If Oracle Cloud is not connected, the alert is all there is from Oracle Cloud.
  Say in the report's summary, in plain words, that Oracle Cloud itself was not
  checked because the Oracle Cloud connector is not connected, and carry on with
  the other connected tools. A cause that rests on the alert alone is a
  hypothesis: word it as one.

## RCA Investigation Workflow (read-only)

During RCA the agent may read the alert's fields, the alarm's metric, and the
named resources and their logs. It must never create, change, suppress or delete
alarms, topics, subscriptions or Events rules.

## Alert State Mapping

| Oracle message | Aurora behaviour |
|---|---|
| alarm `OK_TO_FIRING` | Opens an incident and starts the investigation |
| alarm `REPEAT` | Nothing: the alarm is still firing and its incident is already open |
| alarm `FIRING_TO_OK` or `RESET` | Resolves the incident that the alarm opened |
| event | Opens an incident, which stays open until resolved in Aurora |
| event whose type ends in `.information` | Kept for investigations to read; opens nothing |
