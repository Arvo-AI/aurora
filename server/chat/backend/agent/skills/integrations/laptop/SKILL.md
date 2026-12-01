---
name: laptop
id: laptop
description: "An engineer's laptop running the aurora CLI: read-only aws, kubectl and gh commands run with the login the engineer already has"
category: infrastructure
connection_check:
  method: is_connected_function
  module: chat.backend.agent.tools.laptop_tool
  function: is_laptop_connected
tools:
  - get_laptop_tools
  - laptop_exec
index: "Infrastructure -- read AWS, Kubernetes and GitHub through a connected engineer's laptop (read-only)"
rca_priority: 7
allowed-tools: get_laptop_tools, laptop_exec
metadata:
  author: aurora
  version: "1.0"
---

# Laptop (aurora CLI) Integration

## Overview
This organization connected an engineer's laptop instead of, or as well as, cloud connectors. Aurora holds no credential for what the laptop reaches. A command you send runs on the laptop, with the login the engineer already has, and its output comes back.

Three rules follow from that:

- **Read-only, always.** A command that changes anything is refused, in every mode. Do not look for a way around a refusal; say what you could not check.
- **One program, no shell.** No pipes, `&&`, `;` or redirection. Shape the output with the program's own flags: `--query` and `--output` (aws), `-o jsonpath` and `--no-headers` (kubectl), `--json` and `--jq` (gh).
- **Only while a laptop is online.** A laptop is online while its engineer has a coding agent open. When none is, `laptop_exec` says so. Carry on with what you already have and state what you could not confirm.

**IMPORTANT:** Call `get_laptop_tools` first. It lists the programs each laptop can run and the profiles, clusters and accounts in scope. Use those exact names.

## Instructions

### Tool: get_laptop_tools

`get_laptop_tools()`

Returns each laptop with `online`, its `programs` (each with the names `in_scope`), `found_but_not_run` and `also_configured` (tools the engineer has that Aurora does not run yet), and the `repository` setup was run in.

### Tool: laptop_exec

`laptop_exec(command='aws ecs describe-services --cluster prod --services api --profile work')`

Write the whole command, starting with the program. When a program has more than one name in scope, pick one with `--profile` (aws), `--context` (kubectl) or `--hostname` (gh). A name that is not in scope is refused.

### AWS
- Who am I and where: `aws sts get-caller-identity --profile NAME`
- Services: `aws ecs list-clusters`, `aws ecs describe-services --cluster C --services S`, `aws lambda list-functions`, `aws rds describe-db-instances`
- Alarms and metrics: `aws cloudwatch describe-alarms --state-value ALARM`, `aws cloudwatch get-metric-statistics ...`
- Logs: `aws logs describe-log-groups`, `aws logs filter-log-events --log-group-name G --start-time MS --filter-pattern ERROR --max-items 50`
- Narrow early: `--query` and `--max-items` keep output small. Pass `--region` when the profile's default is not the one you need.

### Kubernetes
- `kubectl get pods -A --context NAME`, `kubectl describe pod POD -n NS`, `kubectl logs POD -n NS --tail=200 --since=1h`
- `kubectl get events -n NS --sort-by=.lastTimestamp`, `kubectl top pods -n NS`, `kubectl get deploy,sts,ds -A`
- What rolled out last: `kubectl rollout history deployment/NAME -n NS` (`rollout status` waits and is refused)
- Secrets are never returned. `kubectl exec`, `port-forward` and anything that writes are refused.

### GitHub
- What changed: `gh pr list --repo ORG/REPO --state merged --limit 10 --json number,title,mergedAt,author`
- Deploys and CI: `gh run list --repo ORG/REPO --limit 10 --json databaseId,name,conclusion,createdAt,headSha`, `gh run view ID --repo ORG/REPO --log-failed`
- One change: `gh pr view N --repo ORG/REPO --json title,body,files`, `gh pr diff N --repo ORG/REPO`
- Plain GETs: `gh api repos/ORG/REPO/commits`, `gh api repos/ORG/REPO/deployments`
- The repository setup was run in is in `get_laptop_tools` under `repository`. Start there.

### RCA Investigation Flow

1. `get_laptop_tools()` to see what is reachable and whether a laptop is online.
2. Confirm the symptom where it shows: alarms, pod status, recent events.
3. Read the logs of the failing component for the incident window.
4. Check what changed just before: `gh run list`, merged pull requests, a deployment's rollout.
5. Follow dependencies one hop at a time, the same way.

### Saving a check
A check that runs on a laptop uses `provider='laptop'` and the full command as you ran it, including `--profile` or `--context`. It runs only while a laptop is online, and is skipped, not failed, when none is.

### What is not reachable
Tools listed under `found_but_not_run` or `also_configured` exist on the engineer's machine and Aurora does not run them yet. When one of them would have answered the question (a Datadog monitor, a PagerDuty incident), say which, so the engineer knows where to look.
