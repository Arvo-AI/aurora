---
name: laptop
id: laptop
description: "An engineer's laptop running the aurora CLI: read-only aws, kubectl, gh, gcloud and az commands, and reads of the monitoring and incident tools the engineer has a login for, run with that login"
category: infrastructure
connection_check:
  method: is_connected_function
  module: chat.backend.agent.tools.laptop_tool
  function: is_laptop_connected
tools:
  - get_laptop_tools
  - laptop_exec
index: "Infrastructure -- read AWS, Google Cloud, Azure, Kubernetes, GitHub and tools such as Datadog, Sentry, Splunk or PagerDuty through a connected engineer's laptop (read-only)"
rca_priority: 7
allowed-tools: get_laptop_tools, laptop_exec
metadata:
  author: aurora
  version: "1.0"
---

# Laptop (aurora CLI) Integration

## Overview
This organization connected an engineer's laptop instead of, or as well as, cloud connectors. Aurora holds no credential for what the laptop reaches. A command you send runs on the laptop, with the login the engineer already has, and its output comes back.

A laptop works for the person who connected it. You can use the laptops of the person this run is for, and the ones their owner shared with the organization. `LAPTOP_NOT_SHARED` means the only laptops connected are colleagues' and not shared: say that, and do not retry. `LAPTOP_BUSY` means the laptop already has as many commands as it takes at once and yours was not sent: send it again after the ones in flight return, and send fewer at a time.

Three rules follow from that:

- **Read-only, always.** A command that changes anything is refused, in every mode. Do not look for a way around a refusal; say what you could not check.
- **One program, no shell.** No pipes, `&&`, `;` or redirection. Shape the output with the program's own flags: `--query` and `--output` (aws, az), `-o jsonpath=...` and `--no-headers` (kubectl), `--json` and `--jq` (gh), `--format` and `--filter` (gcloud).
- **Written plainly.** A command that could be read two ways is refused, so write it one way:
  - The command words come first and together: `kubectl get pods ...`, `gh pr list ...`, `aws ecs list-clusters ...`. Only `--context` and `-n` (kubectl) or aws's own flags (`--profile`, `--region`, `--output`, `--query`) may come before them.
  - A one-letter flag stands by itself with its value as the next word: `-n kube-system`, `-o json`, `-R ORG/REPO`. Never joined: `-owide`, `-Aw` and `-RORG/REPO` are refused.
  - Name a profile, context or repository once.
- **Only while a laptop is online.** A laptop is online while its engineer has a coding agent open. When none is, `laptop_exec` says so. Carry on with what you already have and state what you could not confirm.

**IMPORTANT:** Call `get_laptop_tools` first. It lists the programs each laptop can run, the profiles, clusters, projects and subscriptions in scope, and the tools it reads through their own API. Use those exact names.

## Instructions

### Tool: get_laptop_tools

`get_laptop_tools()`

Returns each laptop with `online`, its `programs` (each with the names `in_scope`), its `apis` (tools read through their own API, each with the `requests` the laptop makes), `found_but_not_run` and `also_configured` (tools the engineer has that Aurora does not run yet), and the `repository` setup was run in.

### Tool: laptop_exec

`laptop_exec(command='aws ecs describe-services --cluster prod --services api --profile work')`

Write the whole command, starting with the program. When a program has more than one name in scope, pick one with `--profile` (aws), `--context` (kubectl), `--project=ID` (gcloud) or `--subscription NAME` (az). For a GitHub server other than github.com, name it in the repository: `--repo HOST/ORG/REPO` (`gh api` takes `--hostname HOST`). A name that is not in scope is refused.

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
- Output formats: `-o json`, `-o yaml`, `-o wide`, `-o name`, or an inline `-o jsonpath=...`, `-o custom-columns=...`, `-o go-template=...`. A format read from a file is refused.
- Which cluster: `kubectl config current-context`, `kubectl config get-contexts`. `kubectl config view` is refused.
- Secrets are never returned. `kubectl exec`, `port-forward` and anything that writes are refused.

### GitHub
- What changed: `gh pr list --repo ORG/REPO --state merged --limit 10 --json number,title,mergedAt,author`
- Deploys and CI: `gh run list --repo ORG/REPO --limit 10 --json databaseId,name,conclusion,createdAt,headSha`, `gh run view ID --repo ORG/REPO --log-failed`
- One change: `gh pr view N --repo ORG/REPO --json title,body,files`, `gh pr diff N --repo ORG/REPO`
- Plain GETs, path first: `gh api repos/ORG/REPO/commits`, `gh api repos/ORG/REPO/deployments --paginate --jq '.[].id'`. Nothing that sets a method, a field or a body.
- Name the repository with `--repo ORG/REPO`, never with a URL.
- The repository setup was run in is in `get_laptop_tools` under `repository`. Start there.

### Google Cloud
The command comes first, then what it names, then every flag written `--name=value` (never `--name value`, never one letter). Reads end in `list` or `describe`.
- `gcloud compute instances list --format=json`, `gcloud compute instances describe VM --zone=ZONE`
- `gcloud container clusters list`, `gcloud run services describe SERVICE --region=REGION`, `gcloud sql instances list`
- Logs: `gcloud logging read 'severity>=ERROR AND resource.type="k8s_container"' --limit=50 --freshness=1h --format=json`
- Also: `gcloud builds log BUILD`, `gcloud compute backend-services get-health NAME --global`, `gcloud functions logs read NAME --region=REGION`
- It runs as the account and in a project in scope. `--account`, `--impersonate-service-account`, another project, and anything under `auth`, `secrets` or `kms` are refused.

### Azure
The command comes first and ends in `list` or `show` (or a `list-...` / `show-...` command). Everything after it is a flag.
- `az vm list -g GROUP -o table`, `az vm show -g GROUP -n NAME`, `az aks show -g GROUP -n CLUSTER`
- Metrics and activity: `az monitor metrics list --resource ID --metric "Percentage CPU" --interval PT1M`, `az monitor activity-log list --offset 1h --max-events 50`
- Logs: `az monitor log-analytics query -w WORKSPACE_ID --analytics-query 'AzureActivity | take 20'`
- It runs in a subscription in scope. A shortened flag (`--sub`), a value from a file (`@file`), `--debug`, and anything that returns keys, connection strings, app settings or tokens are refused.

### Tools read through their API
A tool under `apis` has no program on the laptop. The laptop asks the tool's own API with the login it has there, and makes only the requests listed for that tool under `requests`.
- Write it `api TOOL METHOD PATH`, with the query string in the path: `laptop_exec(command='api datadog GET /api/v1/monitor?group_states=alert')`, `laptop_exec(command='api pagerduty GET /incidents?statuses[]=triggered')`, `laptop_exec(command='api sentry GET /api/0/organizations/ORG/issues/?query=is:unresolved')`.
- A search takes its body after `--data`, as JSON in single quotes: `laptop_exec(command='api datadog POST /api/v2/logs/events/search --data \'{"filter":{"query":"service:api status:error","from":"now-1h","to":"now"},"page":{"limit":50}}\'')`.
- Splunk: `api splunk POST /services/search/jobs/export --data '{"search":"search index=main error | stats count by host","earliest_time":"-1h"}'`. Reading commands only; a search that writes, sends or runs a saved search is refused.
- GraphQL (New Relic, Cloudflare): queries only, `--data '{"query":"{ ... }"}'`.
- The path is a path, never a full address: the laptop decides where the request goes. Use the `settings` shown for the tool (a site, an organization, an account id) to fill the path in.
- An answer longer than 512 KB is cut. Ask for less: a page size, a time window, a narrower query.

### RCA Investigation Flow

1. `get_laptop_tools()` to see what is reachable and whether a laptop is online.
2. Confirm the symptom where it shows: alarms, pod status, recent events.
3. Read the logs of the failing component for the incident window.
4. Check what changed just before: `gh run list`, merged pull requests, a deployment's rollout.
5. Follow dependencies one hop at a time, the same way.

### Saving a check
A check that runs on a laptop uses `provider='laptop'` and the full command as you ran it, including `--profile`, `--context`, `--project=` or `--subscription`. A request to a tool's API can be saved the same way. It runs only while a laptop is online, and is skipped, not failed, when none is.

### What is not reachable
Tools listed under `found_but_not_run` or `also_configured` exist on the engineer's machine and Aurora does not run them yet. When one of them would have answered the question (a Grafana dashboard, a Jira ticket), say which, so the engineer knows where to look.
