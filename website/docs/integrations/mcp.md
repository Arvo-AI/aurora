---
sidebar_position: 4
---

# MCP (Model Context Protocol)

Aurora exposes a focused, token-lean tool surface over [MCP](https://modelcontextprotocol.io/) so external clients (Cursor, Claude Desktop, Windsurf, etc.) can drive real investigations against Aurora without pulling in the full 150-tool agent catalog.

The surface is **hybrid**: a small set of always-visible tools handles the 80% case, and a search-and-call pattern (`search_tools` + `call_tool`) reaches the long tail.

:::info Looking to connect your own MCP server to Aurora?
This page is about external clients calling **into** Aurora. For the reverse — registering an MCP server you own so Aurora can query it during investigations — see [Custom MCP Servers](./custom-mcp-servers.md).
:::

## Tool Tiers

### Tier 1 — Always visible

| Tool | Description |
|------|-------------|
| `list_incidents` | List Aurora incidents, optionally filtered by status |
| `get_incident` | Full incident details with summary, suggestions, citations |
| `incident_findings` | What each RCA sub-agent investigated: role, `tools_used`, citations, follow-ups |
| `incident_finding_detail` | One sub-agent's full finding + per-step `tool_call_history` (the exact tools/steps the RCA ran) |
| `incident_list_alerts` | The incident's correlated alerts: source, title, service, severity, correlation score |
| `get_infrastructure_context` | System topology: environments, services, dependencies, CI/CD, and monitoring — a snapshot of how the system fits together |
| `list_services` | Services in the dependency graph (filters: `resource_type`, `provider`) |
| `service_impact` | Blast radius — downstream services that depend on a given service |
| `list_actions` | List the org's Aurora actions (automations): trigger, mode, run count, last-run status |
| `get_action` | One action's config plus its 20 most recent runs |
| `list_action_runs` | An action's run history: status, timing, errors (`limit`, `offset`) |
| `trigger_rca` | Start a new RCA from a free-text description |
| `knowledge_base_search` | Semantic search across Aurora's ingested docs |
| `search_runbooks` | Unified runbook search across the knowledge base, Confluence, SharePoint |
| `search_tools` | Discover additional tools available behind the long-tail dispatch |
| `call_tool` | Invoke a tool returned by `search_tools` |

#### Tool design philosophy

The MCP surface exposes fast, single-purpose reads (incidents, alerts, topology, service impact, RCA findings, metrics, postmortems, your actions). They return in about a second, so most everyday questions — *"what was my last incident?"*, *"what depends on payments-svc?"* — resolve through these.

To start a new investigation, use `trigger_rca` with a problem description. It creates an incident and dispatches Aurora's full background RCA pipeline — the same pipeline used by the UI's RCA button and webhook-triggered alerts.

The guidance for tool selection is built into the tool descriptions, so this works across MCP clients (Cursor, Claude Desktop/Code, Codex, Windsurf, ...) without any per-client tuning.

### Tier 2 — Connector-gated

These appear in your tool list only when at least one backing integration is connected for the user:

| Tool | Enabling integrations |
|------|----------------------|
| `query_logs` | Datadog · Splunk · Elastic |
| `query_metrics` | Datadog |
| `query_alerts` | Datadog · New Relic · Dynatrace · OpsGenie · incident.io · Splunk · Elastic |
| `query_jira` | Jira (search, get issue) |
| `query_notion` | Notion (list databases, fetch database) |
| `query_bitbucket` | Bitbucket (workspaces, repos, branches, PRs) |

Connect a new integration in the Aurora UI and the corresponding tool appears in your MCP client on its next request — the list is rebuilt per request.

### Tier 3 — Long tail via search

Specific endpoints are not in the upfront list. Discover them with `search_tools("query")` and call them with `call_tool("name", { args })`. The named ones are listed in `server/aurora_mcp/registry.py`. Notable ones reachable here (once the connector is connected):

- **DORA / SRE metrics** — `metrics_mttr`, `metrics_mttd`, `metrics_change_failure_rate`, `metrics_incident_frequency`, …
- **Postmortems** — `postmortem_list`, `postmortem_get_for_incident`, plus exports to Confluence/Jira/Notion
- **CI/CD deployments** — `jenkins_list_deployments`, `cloudbees_list_deployments`, `spinnaker_list_deployments` / `spinnaker_list_applications` / `spinnaker_list_pipelines` / `spinnaker_app_health` (great for *"what deployed right before this incident?"*)
- **Sentry** — `sentry_list_projects`, `sentry_list_issues`, `sentry_list_events`
- **Grafana** — `grafana_list_alerts`
- **Action writes** — `action_create`, `action_update`, `action_delete`, `action_restore_default`, `action_trigger` (the action *reads* are first-class Tier-1 tools above)
- **Logs / metrics, Jira, GitHub, Bitbucket, Notion, Confluence/SharePoint runbooks** — and more

**Everything else** — `search_tools` also returns `operations`: every route of the web app that the token's owner may use, such as creating an action or retiring a monitor. `call_tool` runs one by its route. Commands on your infrastructure go through `chat_with_aurora` with `mode: "agent"`, under the organization's command policy.

**Only from the web app:** every change that only an admin may make (members, roles, teams, connector access, the command policy, organization settings, single sign-on and SCIM), adding a phone number or laptop, and creating, rotating or extending tokens. A step that takes or returns a secret, such as connecting a tool, is refused over MCP, because the secret would pass through an AI model. Use the HTTP API or the CLI for it.

## HTTP API

The same token works over plain HTTP, on the same routes, at `/v1` on the API host:

```bash
curl -H "Authorization: Bearer $AURORA_API_KEY" "$AURORA_API_URL/v1/api/routes?q=new+memory"
curl -H "Authorization: Bearer $AURORA_API_KEY" -H "Content-Type: application/json" \
  -d '{"category":"runbook","title":"Payments","content":"Restart the worker first."}' \
  "$AURORA_API_URL/v1/api/memory/entries"
```

Requests and answers are JSON (an upload is `multipart/form-data`), and the limits, the activity list and the owner's role are the same as over MCP.

## Resources

URI-fetched reference data — costs zero tokens until requested:

| Resource URI | Description |
|-------------|-------------|
| `aurora://catalog/connectors` | The user's connected providers and their status |
| `aurora://catalog/skills` | All skills, with per-user connection status |
| `aurora://incidents/recent` | Last 20 incidents (titles only, no full bodies) |
| `aurora://runbooks/index` | Runbook index per connected doc connector |
| `aurora://health` | Live system health: database, Redis, Celery |

## Prompts

Pre-built workflows your assistant can pick from a menu:

| Prompt | Parameters | Description |
|--------|-----------|-------------|
| `investigate_incident` | `incident_id` | Step-by-step incident investigation |
| `blast_radius_analysis` | `service_name` | Downstream dependencies + active incidents on affected services |
| `triage_alert` | `alert_id` | Triage workflow tying alerts → logs → metrics → recent deploys |
| `summarize_incident` | `incident_id` | Produces a postmortem-shaped summary with citations |

## Authentication

MCP uses per-user Bearer tokens stored in the `mcp_tokens` table. Tokens are resolved directly against Postgres (not via the Flask API) to keep the auth path independent of the main server.

Generate a token from the Aurora UI under **Settings > API Tokens > MCP**. This is the audited path: creating, rotating, revoking or changing the expiry of a token there writes an entry to the audit log. Only admins can generate tokens. An admin makes a token for themselves or for a member who is not an admin: a token made for a member acts as that member and is listed under their name, and the audit log records which admin made it. Members see, rotate and revoke the tokens they hold. Each token needs a note saying what it is for, which admins see beside it, and a lifetime: 30 days, 90 days (the default), a year, a chosen last day, or no expiry. Through the API, `expires_days` is the lifetime in days (90 when it is left out, no expiry when it is `null`), or `expires_at` is the moment it stops working.

Admins see what each token does under **Activity > MCP Tokens**: every tool call and resource read a token makes is recorded with what it ran, whether it succeeded, failed or was refused, and how long it took, and the list can be filtered by token and by outcome. Arguments and results are not recorded. Calls are kept as access history and are not deleted automatically: the page looks back up to a year, or over all time. Recording is best effort, so a tool's reply never waits on it: a call can go unrecorded if the MCP server is under heavy load, its database write fails, or the server stops just after the call. A gap in the list does not prove a token was idle.

Each token can make up to 120 tool calls and resource reads a minute, and 5,000 a day. A call over either limit is refused, with a message saying when to try again. Calls turned away are not recorded one by one: each minute in which a token is over its limit is recorded once, as Over limit, so admins see when it happened. If Aurora cannot look the token up to check its limits, the call is refused with a message to try again. The limits are counted by each MCP server process.

On a self-hosted install with database access, a token can also be inserted directly. A direct insert is not audited:

```sql
INSERT INTO mcp_tokens (user_id, org_id, token, status, access)
VALUES ('<user-id>', '<org-id>', '<token>', 'active', 'full');  -- or 'read_only'
```

Tokens can have an optional `expires_at` timestamp. `last_used_at` is updated automatically.

### What a token can do

A token acts as the member it was made for: the admin who created it, unless they made it for another member. Every call is made with that member's identity, so Aurora applies their current role and organization on each request:

- Only admins can create tokens.
- If the member's role changes, their tokens follow the new role on the next call. Nothing has to be reissued.
- If the member leaves or is removed from the organization, their tokens are revoked and stop resolving. Tokens stay in the organization they were made in, with their activity: they never follow a member to another organization.
- A token an admin made for a member works only while that admin is still an admin and the member is not one. Otherwise it is **paused** until it is rotated: the admin who made it also holds its secret, and should not keep acting as the member after losing the role.
- A token is tied to one organization and never reaches another one's data.

When you generate a token you choose its access:

| Access | What it can do |
|---|---|
| Your role (default) | Whatever its owner can do in Aurora |
| Read-only | Only what a Viewer can do, whatever its owner's role: read incidents, findings, metrics and connected sources, but not change anything: no chat, RCA, action, setting, phone number or memory |

Read-only is enforced by the Aurora API on every call, not by hiding tools from the client.

### Connector limits

Limits an admin sets in **Settings > Organization > Access** apply to MCP tokens the same way they apply in chat and in Slack. If the owner's role or team has no grant for a connector, the token cannot reach it: the connector's tools are not listed, and a direct call is refused. A read-only token is checked as a Viewer in the owner's teams, so a connector closed to viewers is closed to it even when its owner is an admin.

### Who can see and change tokens

Members see, rotate and revoke their own tokens, Viewers included. Admins can switch the list to **Everyone** to see every token in the organization with its owner, the owner's role, its access, and when it was last used, and can revoke any of them. The secret itself is shown once, to whoever created or rotated the token.

- **Rotate** gives a token a new secret and keeps its name, note, owner, access and expiry. The old secret stops working at once. Rotating does not extend a token. Members rotate their own tokens; admins rotate their own and those of members who are not admins, never another admin's. When a member rotates a token an admin made for them, only the member holds the new secret.
- **Change expiry** is for admins, with the same choices as at creation, counted from that day. An expired token given a new date works again with the secret it had. A revoked token stays revoked.
- A read-only token cannot rotate, revoke or change any token.

Each of these is recorded in the audit log, with the old and new dates for an expiry change. The MCP server checks the token on every request, so a revoked or rotated secret is refused from the next call.

## Client Setup

### Cursor

Add to `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "aurora": {
      "url": "<AURORA_MCP_URL>/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_TOKEN>"
      }
    }
  }
}
```

### Claude Desktop

Add to Claude Desktop's MCP config (`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS):

```json
{
  "mcpServers": {
    "aurora": {
      "url": "<AURORA_MCP_URL>/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_TOKEN>"
      }
    }
  }
}
```

### Windsurf

Add to Windsurf's MCP configuration:

```json
{
  "mcpServers": {
    "aurora": {
      "serverUrl": "<AURORA_MCP_URL>/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_MCP_TOKEN>"
      }
    }
  }
}
```

> **Cursor tool cap:** Cursor advertises at most **40 MCP tools** across all configured servers (extras are silently dropped). Aurora's upfront surface is ~22 tools, so it fits comfortably — but if you run several MCP servers, keep an eye on the shared budget.

### Claude Code

Add the server with `claude mcp add`, or in `.mcp.json`:

```json
{
  "mcpServers": {
    "aurora": {
      "url": "<AURORA_MCP_URL>/mcp",
      "headers": { "Authorization": "Bearer <YOUR_MCP_TOKEN>" }
    }
  }
}
```

Claude Code defers MCP tools behind its own tool search. To keep Aurora's entrypoints in context, mark the server `alwaysLoad` in your client config — no server-side change needed.

### Codex

Add to `~/.codex/config.toml`. Codex reads the Bearer token from an environment variable:

```toml
[mcp_servers.aurora]
url = "<AURORA_MCP_URL>/mcp"
bearer_token_env_var = "AURORA_MCP_TOKEN"
```

### Cline

Cline defaults URL-only entries to the SSE transport, which Aurora does not use — set the transport explicitly to streamable HTTP in the server entry to avoid a connection failure.

Replace `<AURORA_MCP_URL>` with your Aurora deployment's MCP endpoint:

| Deployment | `<AURORA_MCP_URL>` |
|-----------|----------|
| Docker Compose (local) | `http://localhost:8811` |
| Docker Compose (remote/VM) | `http://<VM_IP>:8811` |
| Kubernetes (port-forward) | `http://localhost:8811` after `kubectl port-forward svc/aurora-oss-mcp 8811:8811 -n aurora-oss` |
| Kubernetes (ingress) | `https://mcp.yourdomain.com` (see [Kubernetes docs](../deployment/kubernetes#mcp-ingress)) |

## Security Considerations

:::warning External Exposure
The MCP server grants full platform access (under each user's own RBAC and RLS scope) to any client with a valid token. When exposing MCP externally via ingress:

- **Always** place it behind an auth proxy (e.g. oauth2-proxy, nginx `auth_request`) in addition to the Bearer token
- Prefer keeping MCP cluster-internal and using `kubectl port-forward` for developer access
- If you must expose it, use TLS and restrict access by IP or VPN
:::

### What a token can reach

A token reaches the routes of the web app that name a permission its owner has. What stays in the web app, and what is refused over MCP because it carries a secret, is listed in `server/utils/auth/mcp_access.py`. No tool runs a shell command directly: that goes through `chat_with_aurora`, under the organization's command policy.

### When to Use Ingress vs Port-Forward

| Approach | Use Case |
|----------|----------|
| **Port-forward** (recommended) | Individual developer access. No ingress config needed. Secure by default. |
| **Ingress** | Shared team endpoint or CI/CD integrations. Requires auth proxy. |

## Example Usage

Once connected, your AI assistant can interact with Aurora:

```text
"What was my most recent incident?"
→ calls list_incidents(limit=1)   (a direct read — not chat)

"What alerts fired for incident X?"
→ calls incident_list_alerts(incident_id="X")

"What depends on payments-svc?"
→ calls service_impact(name="payments-svc")

"What tools/steps did this RCA use?"
→ calls incident_findings(incident_id="X")
→ then incident_finding_detail(incident_id="X", agent_id="...")

"What's our MTTR over the last 30 days?"
→ calls search_tools(query="mttr dora") → call_tool("metrics_mttr", { period: "30d" })

"Why did checkout-svc page at 3am — dig into it?"
→ calls trigger_rca(issue_description="checkout-svc paged at 3am", service="checkout-svc")
   Creates an incident and starts the full RCA pipeline in the background.
```

These map to the same capabilities you see in the Aurora UI: questions resolve through the fast direct tools (about a second), while `trigger_rca` dispatches Aurora's full agent-driven investigation in the background — the same system prompts and skill loader as the in-app RCA.
