/**
 * Command parsing utilities for tool execution display.
 * Extracts and formats commands from tool inputs for user-friendly display.
 * Extensible for future Pulumi support.
 */

// Helper: Provider-to-CLI mapping
const getProviderCli = (provider: string): string => {
  if (provider === 'gcp') return 'gcloud'
  if (provider === 'aws') return 'aws'
  if (provider === 'azure') return 'az'
  if (provider === 'flyio') return 'fly'
  if (provider === 'oci') return 'oci'
  return ''
}

// Helper: Check if command already has recognized CLI prefix
const RECOGNIZED_CLI_REGEX = /^(gcloud|kubectl|gsutil|bq|aws|az|fly|flyctl|oci)\b/i

export function extractIacAction(toolInput?: string, fallback?: string): string | undefined {
  if (!toolInput) return fallback
  try {
    const parsed = JSON.parse(toolInput.replace(/'/g, '"'))
    const action = parsed?.kwargs?.action ?? parsed?.action
    if (typeof action === 'string') {
      return action
    }
  } catch (error) {
    // Ignore parse errors and fall back to regex/detected value
  }

  const regexMatch = toolInput.match(/"action"\s*:\s*"([^"\\]+)"/)
  if (regexMatch?.[1]) {
    return regexMatch[1]
  }

  const singleQuoteMatch = toolInput.match(/'action'\s*:\s*'([^'\\]+)'/)
  if (singleQuoteMatch?.[1]) {
    return singleQuoteMatch[1]
  }

  return fallback
}

interface ParsedCloudExecCommand {
  command: string
  phase: 'input' | 'output'
}

export function parseCloudExecCommand(
  toolInput: string | undefined,
  toolOutput: any,
  defaultCommand: string
): ParsedCloudExecCommand {
  // Always extract from input when present so we have a fallback if the output
  // is missing, partial, or truncated (sub-agent citations carry truncated
  // output_excerpts that can't be JSON-parsed).
  let inputCommand: string | undefined
  if (toolInput) {
    try {
      const inputStr = typeof toolInput === 'string' ? toolInput : JSON.stringify(toolInput)
      const parsed = JSON.parse(inputStr.replaceAll("'", '"'))
      const raw = parsed.command || parsed.kwargs?.command
      if (raw && typeof raw === 'string') {
        const provider = parsed.provider || parsed.kwargs?.provider
        if (provider) {
          const providerCli = getProviderCli(provider)
          inputCommand = RECOGNIZED_CLI_REGEX.test(raw.trim())
            ? raw
            : providerCli ? `${providerCli} ${raw}` : raw
        } else {
          inputCommand = raw
        }
      }
    } catch (error) {
      console.warn('[parseCloudExecCommand] input parse failed:', {
        input_preview: typeof toolInput === 'string' ? toolInput.substring(0, 100) : '[object]',
        error: error instanceof Error ? error.message : String(error)
      })
    }
  }

  // Output's final_command shows shell substitutions resolved — prefer it when available.
  if (toolOutput) {
    try {
      const outputStr = typeof toolOutput === 'string' ? toolOutput : JSON.stringify(toolOutput)
      const parsed = JSON.parse(outputStr)
      if (parsed.final_command && typeof parsed.final_command === 'string') {
        return { command: parsed.final_command, phase: 'output' }
      }
    } catch (error) {
      console.warn('[parseCloudExecCommand] output parse failed:', {
        output_preview: typeof toolOutput === 'string' ? toolOutput.substring(0, 100) : '[object]',
        error: error instanceof Error ? error.message : String(error)
      })
    }
  }

  return { command: inputCommand ?? defaultCommand, phase: 'input' }
}

/**
 * Render a one-line summary for any `mcp_*` tool call.
 *
 * Named GitHub cases are recognised explicitly; anything else is a
 * customer-registered MCP server (`mcp_<label>_<tool>`) and must NOT be
 * attributed to GitHub, which is what the old catch-all default did -- a
 * Context7 lookup rendered as "GitHub: context7 query docs".
 */
export function parseMcpToolCommand(toolName: string, toolInput: string): string {
  const generic = () => `MCP: ${toolName.replace(/^mcp_/, "").replace(/_/g, " ")}`
  try {
    // Replace single quotes with double quotes to handle Python's str() output
    const parsableCommand = toolInput.replace(/'/g, '"')
    const parsed = JSON.parse(parsableCommand)
    const args = parsed?.kwargs || parsed || {}

    // Customer MCP servers are reached through two dispatcher tools, so the
    // LangChain name is always the same -- the server and tool the user cares
    // about are in the arguments. Handled before the GitHub switch because
    // "call_tool"/"list_tools" are not GitHub tool names.
    if (toolName === "mcp_call_tool") {
      return args.server && args.tool ? `${args.server}: ${args.tool}` : "MCP: call tool"
    }
    if (toolName === "mcp_list_tools") {
      if (args.query) return `MCP: search tools "${args.query}"`
      if (args.server) return `MCP: list ${args.server} tools`
      return "MCP: list servers"
    }

    const githubTool = toolName.replace("mcp_", "")

    switch(githubTool) {
      case "create_or_update_file":
        return `GitHub: Update ${args.path || "file"} in ${args.owner || ""}/${args.repo || ""}`
      case "search_repositories":
        return `GitHub: Search repos "${args.query || ""}"`
      case "list_repositories":
        return `GitHub: List repositories${args.type ? ` (${args.type})` : ""}`
      case "create_repository":
        return `GitHub: Create repo "${args.name || ""}"${args.private ? " (private)" : ""}`
      case "get_file_contents":
        return `GitHub: Get ${args.path || "file"} from ${args.owner || ""}/${args.repo || ""}`
      case "push_files":
        return `GitHub: Push files to ${args.owner || ""}/${args.repo || ""} (${args.branch || "main"})`
      case "create_issue":
        return `GitHub: Create issue in ${args.owner || ""}/${args.repo || ""}: "${args.title || ""}"`
      case "create_pull_request":
        return `GitHub: Create PR in ${args.owner || ""}/${args.repo || ""}: ${args.head || ""} → ${args.base || ""}`
      case "fork_repository":
        return `GitHub: Fork ${args.owner || ""}/${args.repo || ""}`
      case "create_branch":
        return `GitHub: Create branch "${args.branch || ""}" in ${args.owner || ""}/${args.repo || ""}`
      case "list_commits":
        return `GitHub: List commits in ${args.owner || ""}/${args.repo || ""}`
      case "list_issues":
        return `GitHub: List issues in ${args.owner || ""}/${args.repo || ""}`
      case "update_issue":
        return `GitHub: Update issue #${args.issue_number || ""} in ${args.owner || ""}/${args.repo || ""}`
      case "add_issue_comment":
        return `GitHub: Comment on issue #${args.issue_number || ""} in ${args.owner || ""}/${args.repo || ""}`
      case "search_code":
        return `GitHub: Search code "${args.q || args.query || ""}"`
      case "search_issues":
        return `GitHub: Search issues "${args.q || args.query || ""}"`
      case "search_users":
        return `GitHub: Search users "${args.q || args.query || ""}"`
      case "get_issue":
        return `GitHub: Get issue #${args.issue_number || ""} from ${args.owner || ""}/${args.repo || ""}`
      case "get_pull_request":
        return `GitHub: Get PR #${args.pull_number || ""} from ${args.owner || ""}/${args.repo || ""}`
      case "list_pull_requests":
        return `GitHub: List PRs in ${args.owner || ""}/${args.repo || ""}${args.state ? ` (${args.state})` : ""}`
      case "create_pull_request_review":
        return `GitHub: Review PR #${args.pull_number || ""} in ${args.owner || ""}/${args.repo || ""}`
      case "merge_pull_request":
        return `GitHub: Merge PR #${args.pull_number || ""} in ${args.owner || ""}/${args.repo || ""}`
      case "get_pull_request_files":
        return `GitHub: Get files from PR #${args.pull_number || ""} in ${args.owner || ""}/${args.repo || ""}`
      case "get_pull_request_status":
        return `GitHub: Get status of PR #${args.pull_number || ""} in ${args.owner || ""}/${args.repo || ""}`
      case "update_pull_request_branch":
        return `GitHub: Update PR #${args.pull_number || ""} branch in ${args.owner || ""}/${args.repo || ""}`
      case "get_pull_request_comments":
        return `GitHub: Get comments from PR #${args.pull_number || ""} in ${args.owner || ""}/${args.repo || ""}`
      case "get_pull_request_reviews":
        return `GitHub: Get reviews from PR #${args.pull_number || ""} in ${args.owner || ""}/${args.repo || ""}`
      // Context7 MCP tools
      case "context7_get_library_docs":
        return `Context7: get-library-docs ${args.topic ? `"${args.topic}"` : args.context7CompatibleLibraryID || ""}`
      default:
        return generic()
    }
  } catch (error) {
    return generic()
  }
}

export function parseIacToolCommand(
  toolName: string,
  toolInput: string,
  iacAction: string | undefined
): string {
  try {
    const parsableCommand = toolInput.replace(/'/g, '"')
    const parsed = JSON.parse(parsableCommand)

    if (iacAction === 'write' && parsed && parsed.kwargs && parsed.kwargs.path) {
      const filename = parsed.kwargs.path.split('/').pop() || parsed.kwargs.path
      return filename
    } else if (iacAction === 'plan') {
      return "Terraform plan"
    } else if (iacAction === 'apply') {
      return "Terraform apply"
    }
  } catch (error) {
    // Keep existing command on parse failure
  }

  // Fallback based on action
  if (iacAction === 'plan') return "Terraform plan"
  if (iacAction === 'apply') return "Terraform apply"
  if (iacAction === 'write') return "Terraform write"
  
  return toolName.replace(/_/g, " ")
}

export function parseWebSearchCommand(toolInput: string): string {
  try {
    const parsed = JSON.parse(toolInput)
    const query = parsed?.kwargs?.query || parsed?.query
    if (query) {
      return `Search: ${query.length > 50 ? query.substring(0, 50) + '...' : query}`
    }
  } catch {
    // Ignore parse error
  }
  return "web search"
}

export function parseAwsMcpCommand(toolInput: string): string {
  try {
    const parsableCommand = toolInput.replace(/'/g, '"')
    const parsed = JSON.parse(parsableCommand)

    if (parsed && parsed.kwargs && parsed.kwargs.command) {
      return parsed.kwargs.command
    } else if (parsed && parsed.command) {
      return parsed.command
    }
  } catch (error) {
    // Keep existing command on parse failure
  }
  return "AWS command"
}

export function parseAwsSuggestCommand(toolInput: string): string {
  try {
    const parsableCommand = toolInput.replace(/'/g, '"')
    const parsed = JSON.parse(parsableCommand)

    if (parsed && parsed.kwargs && parsed.kwargs.query) {
      return `"${parsed.kwargs.query}"`
    } else if (parsed && parsed.query) {
      return `"${parsed.query}"`
    }
  } catch (error) {
    // Keep existing command on parse failure
  }
  return "Suggest AWS commands"
}

export function parseCorootCommand(toolName: string, toolInput: string): string {
  const args = (() => {
    try {
      const parsed = JSON.parse(toolInput)
      return parsed?.kwargs || parsed || {}
    } catch {
      try {
        const parsable = toolInput.replace(/'/g, '"')
        const parsed = JSON.parse(parsable)
        return parsed?.kwargs || parsed || {}
      } catch {
        return {}
      }
    }
  })()

  const hours = args.lookback_hours != null ? String(args.lookback_hours) : ""
  const window = hours ? ` (${hours}h)` : ""

  const str = (v: unknown): string =>
    v != null && typeof v !== "object" ? String(v) : ""

  switch (toolName) {
    case "coroot_query_metrics": {
      const q = str(args.promql) || str(args.query)
      const truncated = q.length > 60 ? q.substring(0, 57) + "..." : q
      return `Coroot: Query ${truncated ? `\`${truncated}\`` : "metrics"}${window}`
    }
    case "coroot_get_app_detail": {
      const appId = str(args.app_id)
      const short = appId.split(":").pop() || appId
      return `Coroot: App detail${short ? ` — ${short}` : ""}${window}`
    }
    case "coroot_get_app_logs": {
      const appId = str(args.app_id)
      const short = appId.split(":").pop() || appId
      const sev = args.severity ? ` ${str(args.severity)}` : ""
      return `Coroot: App logs${short ? ` — ${short}` : ""}${sev}${window}`
    }
    case "coroot_get_overview_logs": {
      const sev = args.severity ? ` ${str(args.severity)}` : ""
      const filter = args.message_filter ? ` "${str(args.message_filter)}"` : ""
      const k8s = args.kubernetes_only ? " +k8s-events" : ""
      return `Coroot: Overview logs${sev}${filter}${k8s}${window}`
    }
    case "coroot_get_incidents":
      return `Coroot: Incidents${window}`
    case "coroot_get_incident_detail":
      return `Coroot: Incident detail — ${str(args.incident_key) || "?"}`
    case "coroot_get_applications":
      return `Coroot: List applications${window}`
    case "coroot_get_service_map":
      return `Coroot: Service map${window}`
    case "coroot_get_traces": {
      const svc = args.service_name ? ` — ${str(args.service_name)}` : ""
      const err = args.status_error ? " (errors)" : ""
      const tid = str(args.trace_id)
      const tidLabel = tid ? ` trace:${tid.substring(0, 8)}` : ""
      return `Coroot: Traces${svc}${err}${tidLabel}${window}`
    }
    case "coroot_get_deployments":
      return `Coroot: Deployments${window}`
    case "coroot_get_nodes":
      return `Coroot: Nodes${window}`
    case "coroot_get_node_detail":
      return `Coroot: Node — ${str(args.node_name) || "?"}${window}`
    case "coroot_get_costs":
      return `Coroot: Cost breakdown${window}`
    case "coroot_get_risks":
      return `Coroot: Risks${window}`
    default: {
      const clean = toolName.replace("coroot_", "").replace(/_/g, " ")
      return `Coroot: ${clean}${window}`
    }
  }
}

export function parseSQLServerCommand(toolName: string, toolInput: string): string {
  if (toolName === "sqlserver_list_queries") return "SQL Server: Approved queries"
  const args = (() => {
    try {
      const parsed = JSON.parse(toolInput)
      return parsed?.kwargs || parsed || {}
    } catch {
      return {}
    }
  })()
  const query = typeof args.query === "string" ? args.query : "?"
  const on = typeof args.database === "string" && args.database ? ` on ${args.database}` : ""
  return `SQL Server: ${query}${on}`
}

export function parseRedisCommand(toolName: string, toolInput: string): string {
  if (toolName === "redis_list_instances") return "Redis: Connected instances"
  const args = (() => {
    try {
      const parsed = JSON.parse(toolInput)
      return parsed?.kwargs || parsed || {}
    } catch {
      return {}
    }
  })()
  const text = (value: unknown): string => (typeof value === "string" ? value : "")
  const node = text(args.node) ? `, node ${text(args.node)}` : ""
  const on = text(args.instance) ? ` on ${text(args.instance)}${node}` : node.replace(", ", " on ")
  switch (toolName) {
    case "redis_overview":
      return `Redis: Memory, clients and replication${on}`
    case "redis_slowlog":
      return `Redis: Slow commands${on}`
    case "redis_clients":
      return `Redis: Connected clients${on}`
    case "redis_scan_keys":
      return `Redis: Key names and sizes matching ${text(args.pattern) || "*"}${on}`
    default:
      return `Redis: ${toolName.replace("redis_", "").replace(/_/g, " ")}`
  }
}

export function parseRabbitMQCommand(toolName: string, toolInput: string): string {
  const args = (() => {
    try {
      const parsed = JSON.parse(toolInput)
      return parsed?.kwargs || parsed || {}
    } catch {
      return {}
    }
  })()
  const asText = (value: unknown): string => {
    if (typeof value === "string") return value
    if (typeof value === "number" || typeof value === "boolean") return String(value)
    return ""
  }
  const vhost = asText(args.vhost)
  // Several brokers can be connected. Name the one the call targeted.
  const broker = asText(args.account_id)
  const on = broker ? ` on ${broker}` : ""
  const inVhost = vhost ? ` (${vhost})` : ""
  const where = inVhost + on

  switch (toolName) {
    case "rabbitmq_list_brokers":
      return "RabbitMQ: Connected brokers"
    case "rabbitmq_get_overview":
      return `RabbitMQ: Cluster overview${on}`
    case "rabbitmq_list_nodes":
      return `RabbitMQ: Nodes${on}`
    case "rabbitmq_list_queues": {
      const match = asText(args.name)
      const matching = match ? ` matching ${match}` : ""
      return `RabbitMQ: Queues${matching}${where}`
    }
    case "rabbitmq_get_queue":
      return `RabbitMQ: Queue ${asText(args.name) || "?"}${where}`
    case "rabbitmq_list_exchanges":
      return `RabbitMQ: Exchanges${where}`
    case "rabbitmq_list_bindings":
      return `RabbitMQ: Bindings for ${asText(args.queue) || "?"}${where}`
    case "rabbitmq_list_connections":
      return `RabbitMQ: Connections${where}`
    case "rabbitmq_list_consumers":
      return `RabbitMQ: Consumers${where}`
    case "rabbitmq_health_checks":
      return `RabbitMQ: Health checks${on}`
    default: {
      const clean = toolName.replace("rabbitmq_", "").replace(/_/g, " ")
      return `RabbitMQ: ${clean}`
    }
  }
}

export function parseGitHubRcaCommand(toolInput: string): string {
  try {
    const parsableCommand = toolInput.replace(/'/g, '"')
    const parsed = JSON.parse(parsableCommand)
    const args = parsed?.kwargs || parsed || {}
    const action = args.action || "investigate"
    const repo = args.repo || ""

    switch(action) {
      case "deployment_check":
        return `GitHub: Check deployments${repo ? ` in ${repo}` : ""}`
      case "commits":
        return `GitHub: List recent commits${repo ? ` in ${repo}` : ""}`
      case "diff":
        const sha = args.commit_sha ? ` (${args.commit_sha.substring(0, 7)})` : ""
        return `GitHub: Get commit diff${sha}${repo ? ` in ${repo}` : ""}`
      case "pull_requests":
        return `GitHub: List merged PRs${repo ? ` in ${repo}` : ""}`
      default:
        return `GitHub: ${action.replace(/_/g, " ")}`
    }
  } catch (error) {
    return "GitHub: investigate"
  }
}

export function parseGitLabToolCommand(toolInput: string): string {
  try {
    const parsableCommand = toolInput.replace(/'/g, '"')
    const parsed = JSON.parse(parsableCommand)
    const args = parsed?.kwargs || parsed || {}
    const action = args.action || "investigate"
    const repo = args.repo || ""

    switch(action) {
      case "list_projects":
        return "GitLab: List connected projects"
      case "get_file_contents":
        return `GitLab: Read ${args.file_path || "file"}${repo ? ` in ${repo}` : ""}`
      case "find_in_file":
        return `GitLab: Find "${args.query || ""}" in ${args.file_path || "file"}`
      case "get_directory_tree":
        return `GitLab: List ${args.file_path || "/"}${repo ? ` in ${repo}` : ""}`
      case "search_code":
        return `GitLab: Search code "${args.query || ""}"${repo ? ` in ${repo}` : ""}`
      case "deployment_check":
        return `GitLab: Check pipelines${repo ? ` in ${repo}` : ""}`
      case "commits":
        return `GitLab: List recent commits${repo ? ` in ${repo}` : ""}`
      case "diff": {
        const sha = args.commit_sha ? ` (${args.commit_sha.substring(0, 7)})` : ""
        return `GitLab: Get commit diff${sha}${repo ? ` in ${repo}` : ""}`
      }
      case "merge_requests":
        return `GitLab: List merged MRs${repo ? ` in ${repo}` : ""}`
      case "suggest_fix":
        return `GitLab: Suggest fix${args.file_path ? ` for ${args.file_path.split('/').pop()}` : ""}`
      case "apply_fix":
        return `GitLab: Apply fix${args.suggestion_id ? ` #${args.suggestion_id}` : ""}`
      case "commit_terraform":
        return `GitLab: Push Terraform${repo ? ` to ${repo}` : ""}`
      case "create_branch": {
        const branch = args.branch || ""
        const base = args.target_branch || "default"
        return `GitLab: Create branch${branch ? ` '${branch}'` : ""}${repo ? ` in ${repo}` : ""} from ${base}`
      }
      case "push_files": {
        const filePath = args.file_path ? args.file_path.split('/').pop() : ""
        const branch = args.branch || ""
        return `GitLab: Push${filePath ? ` ${filePath}` : " files"}${branch ? ` to ${branch}` : ""}${repo ? ` in ${repo}` : ""}`
      }
      case "create_merge_request": {
        const branch = args.branch || ""
        const target = args.target_branch || "default"
        return `GitLab: Create MR from ${branch || "branch"} → ${target}${repo ? ` in ${repo}` : ""}`
      }
      case "delete_branch": {
        const branch = args.branch || ""
        return `GitLab: Delete branch${branch ? ` '${branch}'` : ""}${repo ? ` in ${repo}` : ""}`
      }
      default:
        return `GitLab: ${action.replace(/_/g, " ")}`
    }
  } catch {
    return "GitLab Tool"
  }
}

function parseCIRcaCommand(toolInput: string, label: string): string {
  try {
    let parsed: Record<string, unknown> | null = null
    try {
      parsed = JSON.parse(toolInput)
    } catch {
      parsed = JSON.parse(toolInput.replace(/'/g, '"'))
    }
    const args = ((parsed as Record<string, unknown>)?.kwargs || parsed || {}) as Record<string, unknown>
    const action = (args.action as string) || "investigate"
    const jobPath = args.job_path || ""
    const buildNumber = args.build_number
    const service = args.service || ""
    const pipelineName = args.pipeline_name || ""
    const nodeId = args.node_id || ""

    const jobRef = jobPath ? (buildNumber ? `${jobPath} #${buildNumber}` : jobPath) : ""
    const pipelineRef = pipelineName ? (args.run_number ? `${pipelineName} #${args.run_number}` : pipelineName) : ""

    switch(action) {
      case "recent_deployments":
        return `${label}: Recent deployments${service ? ` for ${service}` : ""}`
      case "build_detail":
        return `${label}: Build details${jobRef ? ` for ${jobRef}` : ""}`
      case "pipeline_stages":
        return `${label}: Pipeline stages${jobRef ? ` for ${jobRef}` : ""}`
      case "stage_log":
        return `${label}: Stage log${nodeId ? ` (${nodeId})` : ""}${jobRef ? ` for ${jobRef}` : ""}`
      case "build_logs":
        return `${label}: Console output${jobRef ? ` for ${jobRef}` : ""}`
      case "test_results":
        return `${label}: Test results${jobRef ? ` for ${jobRef}` : ""}`
      case "blue_ocean_run":
        return `${label}: Blue Ocean run${pipelineRef ? ` for ${pipelineRef}` : ""}`
      case "blue_ocean_steps":
        return `${label}: Blue Ocean steps${nodeId ? ` (${nodeId})` : ""}${pipelineRef ? ` for ${pipelineRef}` : ""}`
      case "trace_context":
        return `${label}: Trace context${jobRef ? ` for ${jobRef}` : ""}`
      default:
        return `${label}: ${action.replace(/_/g, " ")}`
    }
  } catch (error) {
    return `${label}: investigate`
  }
}

export function parseJenkinsRcaCommand(toolInput: string): string {
  return parseCIRcaCommand(toolInput, "Jenkins")
}

export function parseCloudbeesRcaCommand(toolInput: string): string {
  return parseCIRcaCommand(toolInput, "CloudBees")
}

export function parseNewRelicCommand(toolInput: string): string {
  try {
    let parsed: Record<string, unknown> | null = null
    try {
      parsed = JSON.parse(toolInput)
    } catch {
      parsed = JSON.parse(toolInput.replace(/'/g, '"'))
    }
    const args = ((parsed as Record<string, unknown>)?.kwargs || parsed || {}) as Record<string, unknown>
    const resourceType = (args.resource_type as string) || ""
    const query = (args.query as string) || ""
    const timeRange = (args.time_range as string) || ""

    switch (resourceType.toLowerCase()) {
      case "nrql": {
        const upper = (query || "").toUpperCase()
        let label = "Query data"
        if (upper.includes("FROM TRANSACTION")) label = "Query transactions"
        else if (upper.includes("FROM LOG")) label = "Query logs"
        else if (upper.includes("FROM SYSTEMSAMPLE") || upper.includes("FROM PROCESSSAMPLE")) label = "Query infrastructure"
        else if (upper.includes("FROM SYNTHETICSCHECK")) label = "Query synthetics"
        else if (upper.includes("FROM SPAN") || upper.includes("FROM DISTRIBUTEDTRACING")) label = "Query traces"
        else if (upper.includes("FROM METRIC")) label = "Query metrics"
        else if (upper.includes("ERROR")) label = "Query errors"
        const time = timeRange ? ` — ${timeRange}` : ""
        return `New Relic: ${label}${time}`
      }
      case "issues": {
        return "New Relic: Fetch alert issues"
      }
      case "entities": {
        const search = query.split("|")[0]?.trim() || ""
        return search ? `New Relic: Search entities — ${search}` : "New Relic: Search entities"
      }
      default:
        return `New Relic: ${resourceType || "query"}`
    }
  } catch {
    return "New Relic: Query"
  }
}

export function parseElasticCommand(toolName: string, toolInput: string): string {
  const fallback = toolName.replace(/^elastic_/, "").replace(/_/g, " ")
  try {
    let parsed: Record<string, unknown> | null = null
    try {
      parsed = JSON.parse(toolInput)
    } catch {
      parsed = JSON.parse(toolInput.replace(/'/g, '"'))
    }
    const args = ((parsed as Record<string, unknown>)?.kwargs || parsed || {}) as Record<string, unknown>
    const index = (args.index as string) || ""
    const timeRange = (args.time_range as string) || ""
    const window = timeRange ? ` (last ${timeRange})` : ""

    switch (toolName) {
      case "elastic_list_indices": {
        const pattern = (args.pattern as string) || "*"
        return `Elastic: List indices matching ${pattern}`
      }
      case "elastic_get_fields": {
        const prefix = (args.prefix as string) || ""
        const prefixNote = prefix ? ` (${prefix}*)` : ""
        return `Elastic: Get fields for ${index || "logs-*"}${prefixNote}`
      }
      case "elastic_search_logs": {
        const query = (args.query as string) || "*"
        return `Elastic: Search ${index || "logs-*"} for "${query}"${window}`
      }
      case "elastic_esql": {
        const query = ((args.query as string) || "").replace(/\s+/g, " ").trim()
        const short = query.length > 80 ? `${query.slice(0, 77)}…` : query
        return `Elastic: ES|QL ${short}${window}`
      }
      case "elastic_get_alerts": {
        const status = (args.status as string) || "active"
        const hoursValue = typeof args.hours === "number" || typeof args.hours === "string" ? String(args.hours) : ""
        const hours = hoursValue ? ` (last ${hoursValue}h)` : ""
        return `Elastic: Get ${status} Kibana alerts${hours}`
      }
      default:
        return `Elastic: ${fallback}`
    }
  } catch {
    return `Elastic: ${fallback}`
  }
}

// "Railway: deploy logs 4f2a9c1e (@level:error)" in place of the raw arguments.
export function parseRailwayCommand(toolName: string, toolInput: string): string {
  let args: Record<string, unknown> = {}
  try {
    const parsed = JSON.parse(toolInput)
    args = parsed?.kwargs || parsed || {}
  } catch {
    // Not JSON yet (still streaming): the tool's name alone.
  }
  const short = (value: unknown) => (typeof value === "string" && value ? ` ${value.substring(0, 8)}` : "")
  if (toolName === "railway_get_logs") {
    const kind = typeof args.kind === "string" ? args.kind : "deploy"
    const what = kind === "events" ? "deployment events" : `${kind} logs`
    const filter = typeof args.filter === "string" && args.filter ? ` (${args.filter})` : ""
    return `Railway: ${what}${short(args.deployment_id)}${filter}`
  }
  if (toolName === "railway_list_deployments") {
    return `Railway: deployments${short(args.service_id || args.project_id)}`
  }
  if (toolName === "railway_get_metrics") {
    const hours = typeof args.hours === "number" ? ` (last ${args.hours}h)` : ""
    return `Railway: metrics${short(args.service_id || args.project_id)}${hours}`
  }
  return `Railway: ${toolName.replace(/^railway_(get_)?/, "").replace(/_/g, " ")}${short(args.project_id)}`
}

export function parseCloudflareCommand(toolName: string, toolInput: string): string {
  const args = (() => {
    try {
      const parsed = JSON.parse(toolInput)
      return parsed?.kwargs || parsed || {}
    } catch {
      try {
        const parsed = JSON.parse(toolInput.replace(/'/g, '"'))
        return parsed?.kwargs || parsed || {}
      } catch {
        return {}
      }
    }
  })()

  if (toolName === "cloudflare_list_zones") {
    return "Cloudflare: List zones"
  }

  if (toolName === "query_cloudflare") {
    const resource = args.resource_type || "query"
    const label = resource.replace(/_/g, " ")
    const parts: string[] = []
    if (args.since) parts.push(`since ${args.since}`)
    if (args.until) parts.push(`until ${args.until}`)
    if (args.limit && args.limit !== 50) parts.push(`limit ${args.limit}`)
    if (args.zone_id) parts.push(args.zone_id.substring(0, 8))
    const detail = parts.length ? ` (${parts.join(", ")})` : ""
    return `Cloudflare: ${label}${detail}`
  }

  if (toolName === "cloudflare_action") {
    const action = args.action_type || "action"
    const actionLabels: Record<string, string> = {
      purge_cache: "Purge cache",
      security_level: `Security level → ${args.value || "?"}`,
      development_mode: `Dev mode → ${args.value || "?"}`,
      dns_update: `Update DNS record${args.record_id ? ` ${args.record_id.substring(0, 8)}` : ""}`,
      toggle_firewall_rule: `${args.paused ? "Disable" : "Enable"} firewall rule`,
    }
    return `Cloudflare: ${actionLabels[action] || action.replace(/_/g, " ")}`
  }

  return `Cloudflare: ${toolName.replace(/cloudflare_?/g, "").replace(/_/g, " ") || "query"}`
}

export function parseSlackCommand(toolName: string, toolInput: string): string {
  let args: Record<string, any> = {}
  try {
    args = JSON.parse(toolInput.replace(/'/g, '"'))
    if (args.kwargs) args = { ...args, ...args.kwargs }
  } catch {
    // fall through
  }

  if (toolName === "list_slack_channels") {
    return "Slack: List channels"
  }

  if (toolName === "list_slack_users") {
    const name = typeof args.name === "string" ? args.name.trim() : ""
    return name ? `Slack: Find users (${name})` : "Slack: Find users"
  }

  if (toolName === "get_channel_history") {
    const parts: string[] = []
    if (args.channel_id) parts.push(`#${args.channel_id}`)
    if (args.oldest) parts.push(`from ${args.oldest}`)
    if (args.latest) parts.push(`to ${args.latest}`)
    if (args.limit && args.limit !== 100) parts.push(`limit ${args.limit}`)
    const detail = parts.length ? ` (${parts.join(", ")})` : ""
    return `Slack: Get channel history${detail}`
  }

  if (toolName === "get_thread_replies") {
    const parts: string[] = []
    if (args.channel_id) parts.push(`#${args.channel_id}`)
    if (args.thread_ts) parts.push(`thread ${args.thread_ts}`)
    const detail = parts.length ? ` (${parts.join(", ")})` : ""
    return `Slack: Get thread replies${detail}`
  }

  return `Slack: ${toolName.replace(/slack_?/g, "").replace(/_/g, " ")}`
}

function parseToolJson(raw: string): Record<string, unknown> | null {
  const trimmed = raw.trim()
  // Tool args and results are JSON objects. Arrays and plain text are not.
  if (!trimmed.startsWith("{")) return null
  try {
    const parsed = JSON.parse(trimmed)
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? parsed as Record<string, unknown>
      : null
  } catch {
    try {
      const parsed = JSON.parse(trimmed.replace(/'/g, '"'))
      return parsed && typeof parsed === "object" && !Array.isArray(parsed)
        ? parsed as Record<string, unknown>
        : null
    } catch {
      return null
    }
  }
}

function splunkInstanceName(accountId: string, serverName?: string): string {
  if (serverName && serverName !== accountId) {
    return `${serverName} (${accountId})`
  }
  return accountId
}

/** Which Splunk a tool call hit. Prefer the result, then the requested account. */
export function splunkInstanceLabel(toolInput: string, toolOutput?: string): string {
  const output = toolOutput ? parseToolJson(toolOutput) : null
  const instances = output?.instances
  // Fan-out and single-target results both list the instances that were called.
  if (Array.isArray(instances) && instances.length > 0) {
    return instances
      .map((item) => {
        if (!item || typeof item !== "object") return ""
        const row = item as Record<string, unknown>
        const accountId = typeof row.account_id === "string" ? row.account_id : ""
        const serverName = typeof row.server_name === "string" ? row.server_name : ""
        return accountId ? splunkInstanceName(accountId, serverName) : ""
      })
      .filter(Boolean)
      .join(", ")
  }
  const byAccount = output?.results_by_account
  if (byAccount && typeof byAccount === "object" && !Array.isArray(byAccount)) {
    return Object.entries(byAccount as Record<string, unknown>)
      .map(([accountId, item]) => {
        const serverName = item && typeof item === "object"
          ? String((item as Record<string, unknown>).server_name || "")
          : ""
        return splunkInstanceName(accountId, serverName)
      })
      .join(", ")
  }
  const outputAccount = typeof output?.account_id === "string" ? output.account_id : ""
  const outputServer = typeof output?.server_name === "string" ? output.server_name : ""
  if (outputAccount) return splunkInstanceName(outputAccount, outputServer)

  const parsed = parseToolJson(toolInput)
  const args = (parsed?.kwargs && typeof parsed.kwargs === "object"
    ? parsed.kwargs
    : parsed) as Record<string, unknown> | null
  const requested = typeof args?.account_id === "string" ? args.account_id : ""
  // No account yet — the call is fanning out across every granted instance.
  return requested || "all connected instances"
}

export function parseSplunkCommand(toolName: string, toolInput: string, toolOutput?: string): string {
  const parsed = parseToolJson(toolInput)
  const args = (parsed?.kwargs && typeof parsed.kwargs === "object"
    ? parsed.kwargs
    : parsed || {}) as Record<string, unknown>
  const on = `on ${splunkInstanceLabel(toolInput, toolOutput)}`

  if (toolName === "search_splunk") {
    const query = String(args.query || "").replace(/\s+/g, " ").trim()
    const short = query.length > 80 ? `${query.slice(0, 77)}…` : query
    return short ? `Splunk: Search ${on} — ${short}` : `Splunk: Search ${on}`
  }
  if (toolName === "list_splunk_indexes") {
    return `Splunk: List indexes ${on}`
  }
  if (toolName === "list_splunk_sourcetypes") {
    const index = typeof args.index === "string" && args.index ? ` in ${args.index}` : ""
    return `Splunk: List sourcetypes${index} ${on}`
  }
  return `Splunk: ${toolName.replace(/_/g, " ")} ${on}`
}