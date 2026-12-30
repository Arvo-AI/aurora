"use client"

import * as React from "react"
import { cn } from "@/lib/utils"
import { useTheme } from "next-themes"

interface CommandLogoProps {
  command?: string
  toolName?: string
  provider?: string
  className?: string
}

// Theme-aware GitHub logo component
const GitHubLogo: React.FC = () => {
  const { theme } = useTheme()
  const isDark = theme === 'dark'
  
  return (
    <img 
      src={isDark ? "/github-mark-white.png" : "/github-mark.svg"} 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="GitHub"
      onError={(e) => console.error('Failed to load GitHub logo:', e)}
    />
  )
}

// Logo components using actual logo files from public directory
const logos = {
  azure: (
    <img 
      src="/azure.ico" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="Azure CLI"
      onError={(e) => console.error('Failed to load Azure logo:', e)}
    />
  ),
  gcp: (
    <img 
      src="/google-cloud-svgrepo-com.svg" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="Google Cloud"
      onError={(e) => console.error('Failed to load GCP logo:', e)}
    />
  ),
  aws: (
    <img 
      src="/aws.ico" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="AWS CLI"
      onError={(e) => console.error('Failed to load AWS logo:', e)}
    />
  ),
  kubernetes: (
    <img 
      src="/kubernetes-svgrepo-com.svg" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="Kubernetes"
      onError={(e) => console.error('Failed to load Kubernetes logo:', e)}
    />
  ),
  terraform: (
    <img 
      src="/terraform-icon-svgrepo-com.svg" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="Terraform"
      onError={(e) => console.error('Failed to load Terraform logo:', e)}
    />
  ),
  docker: (
    <img 
      src="/docker-svgrepo-com.svg" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="Docker"
      onError={(e) => console.error('Failed to load Docker logo:', e)}
    />
  ),
  helm: (
    <img 
      src="/helm-svgrepo-com.svg" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="Helm"
      onError={(e) => console.error('Failed to load Helm logo:', e)}
    />
  ),
  git: (
    <img 
      src="/git-merge-svgrepo-com.svg" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="Git"
      onError={(e) => console.error('Failed to load Git logo:', e)}
    />
  ),
  ovh: (
    <img 
      src="/ovh.svg" 
      className="w-4 h-4 min-w-4 min-h-4 object-contain" 
      alt="OVH Cloud"
      onError={(e) => console.error('Failed to load OVH logo:', e)}
    />
  ),
  scaleway: (
    <img
      src="/scaleway.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Scaleway"
      onError={(e) => console.error('Failed to load Scaleway logo:', e)}
    />
  ),
  oci: <img src="/oci.png" className="w-4 h-4 min-w-4 min-h-4 object-contain" alt="Oracle Cloud" />,
  tailscale: (
    <img
      src="/tailscale.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Tailscale"
      onError={(e) => console.error('Failed to load Tailscale logo:', e)}
    />
  ),
  flyio: (
    <img
      src="/flyio.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Fly.io"
      onError={(e) => console.error('Failed to load Fly.io logo:', e)}
    />
  ),
  splunk: (
    <img
      src="/splunk.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Splunk"
      onError={(e) => console.error('Failed to load Splunk logo:', e)}
    />
  ),
  elastic: (
    <img
      src="/elastic.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Elastic"
      onError={(e) => console.error('Failed to load Elastic logo:', e)}
    />
  ),
  jenkins: (
    <img
      src="/jenkins.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Jenkins"
      onError={(e) => console.error('Failed to load Jenkins logo:', e)}
    />
  ),
  cloudbees: (
    <img
      src="/cloudbees.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="CloudBees"
      onError={(e) => console.error('Failed to load CloudBees logo:', e)}
    />
  ),
  spinnaker: (
    <img
      src="/spinnaker.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Spinnaker"
      onError={(e) => console.error('Failed to load Spinnaker logo:', e)}
    />
  ),
  coroot: (
    <img
      src="/coroot.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Coroot"
      onError={(e) => console.error('Failed to load Coroot logo:', e)}
    />
  ),
  rabbitmq: (
    <img
      src="/rabbitmq.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="RabbitMQ"
      onError={(e) => console.error('Failed to load RabbitMQ logo:', e)}
    />
  ),
  redis: (
    <img
      src="/redis.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Redis"
      onError={(e) => console.error('Failed to load Redis logo:', e)}
    />
  ),
  sqlserver: (
    <img
      src="/sqlserver.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="SQL Server"
    />
  ),
  dynatrace: (
    <img
      src="/dynatrace.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Dynatrace"
      onError={(e) => console.error('Failed to load Dynatrace logo:', e)}
    />
  ),
  datadog: (
    <img
      src="/datadog.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Datadog"
      onError={(e) => console.error('Failed to load Datadog logo:', e)}
    />
  ),
  newrelic: (
    <img
      src="/newrelic.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="New Relic"
      onError={(e) => console.error('Failed to load New Relic logo:', e)}
    />
  ),
  thousandeyes: (
    <img
      src="/thousandeyes.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="ThousandEyes"
      onError={(e) => console.error('Failed to load ThousandEyes logo:', e)}
    />
  ),
  railway: (
    <img
      src="/railway.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain dark:invert"
      alt="Railway"
    />
  ),
  cloudflare: (
    <img
      src="/cloudflare.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Cloudflare"
      onError={(e) => console.error('Failed to load Cloudflare logo:', e)}
    />
  ),
  bitbucket: (
    <img
      src="/bitbucket.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Bitbucket"
      onError={(e) => console.error('Failed to load Bitbucket logo:', e)}
    />
  ),
  gitlab: (
    <img
      src="/gitlab.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="GitLab"
      onError={(e) => console.error('Failed to load GitLab logo:', e)}
    />
  ),
  sharepoint: (
    <img
      src="/sharepoint.png"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="SharePoint"
      onError={(e) => console.error('Failed to load SharePoint logo:', e)}
    />
  ),
  jira: (
    <img
      src="/jira.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Jira"
      onError={(e) => console.error('Failed to load Jira logo:', e)}
    />
  ),
  confluence: (
    <img
      src="/confluence.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Confluence"
      onError={(e) => console.error('Failed to load Confluence logo:', e)}
    />
  ),
  notion: (
    <img
      src="/notion.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Notion"
      onError={(e) => console.error('Failed to load Notion logo:', e)}
    />
  ),
  opsgenie: (
    <img
      src="/opsgenie.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="OpsGenie / JSM"
      onError={(e) => console.error('Failed to load OpsGenie logo:', e)}
    />
  ),
  slack: (
    <img
      src="/slack.png"
      className="w-4 h-4 min-w-4 min-h-4 object-contain"
      alt="Slack"
      onError={(e) => console.error('Failed to load Slack logo:', e)}
    />
  ),
  postmortem: (
    <svg
      className="w-4 h-4 min-w-4 min-h-4 text-zinc-400"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      viewBox="0 0 24 24"
      xmlns="http://www.w3.org/2000/svg"
    >
      <path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z" />
      <polyline points="14 2 14 8 20 8" />
      <line x1="16" y1="13" x2="8" y2="13" />
      <line x1="16" y1="17" x2="8" y2="17" />
      <line x1="10" y1="9" x2="8" y2="9" />
    </svg>
  ),
  incidentio: (
    <img
      src="/incidentio.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain rounded-sm"
      alt="incident.io"
      onError={(e) => console.error('Failed to load incident.io logo:', e)}
    />
  ),
  servicenow: (
    <img
      src="/servicenow.svg"
      className="w-4 h-4 min-w-4 min-h-4 object-contain rounded-sm"
      alt="ServiceNow"
      onError={(e) => console.error('Failed to load ServiceNow logo:', e)}
    />
  ),
  web: (
    <svg
      className="w-4 h-4 min-w-4 min-h-4 text-blue-600 dark:text-blue-400"
      fill="currentColor"
      viewBox="0 0 24 24"
      xmlns="http://www.w3.org/2000/svg"
    >
      <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-1 17.93c-3.94-.49-7-3.85-7-7.93 0-.62.08-1.21.21-1.79L9 15v1c0 1.1.9 2 2 2v1.93zm6.9-2.54c-.26-.81-1-1.39-1.9-1.39h-1v-3c0-.55-.45-1-1-1H8v-2h2c.55 0 1-.45 1-1V7h2c1.1 0 2-.9 2-2v-.41c2.93 1.19 5 4.06 5 7.41 0 2.08-.8 3.97-2.1 5.39z"/>
    </svg>
  ),
  knowledgeBase: (
    <svg
      className="w-4 h-4 min-w-4 min-h-4 text-purple-600 dark:text-purple-400"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      viewBox="0 0 24 24"
      xmlns="http://www.w3.org/2000/svg"
    >
      <path strokeLinecap="round" strokeLinejoin="round" d="M12 6.253v13m0-13C10.832 5.477 9.246 5 7.5 5S4.168 5.477 3 6.253v13C4.168 18.477 5.754 18 7.5 18s3.332.477 4.5 1.253m0-13C13.168 5.477 14.754 5 16.5 5c1.747 0 3.332.477 4.5 1.253v13C19.832 18.477 18.247 18 16.5 18c-1.746 0-3.332.477-4.5 1.253" />
    </svg>
  ),
  loadSkill: (
    <svg
      className="w-4 h-4 min-w-4 min-h-4 text-teal-500 dark:text-teal-400"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      viewBox="0 0 24 24"
      xmlns="http://www.w3.org/2000/svg"
    >
      <circle cx="12" cy="12" r="3" />
      <line x1="12" y1="3" x2="12" y2="9" />
      <line x1="5.5" y1="17.5" x2="9.5" y2="14" />
      <line x1="18.5" y1="17.5" x2="14.5" y2="14" />
      <circle cx="12" cy="3" r="1.5" fill="currentColor" />
      <circle cx="5.5" cy="17.5" r="1.5" fill="currentColor" />
      <circle cx="18.5" cy="17.5" r="1.5" fill="currentColor" />
    </svg>
  ),
  rcaUpdate: (
    <svg
      className="w-4 h-4 min-w-4 min-h-4 text-red-600 dark:text-red-400"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      viewBox="0 0 24 24"
      xmlns="http://www.w3.org/2000/svg"
    >
      <path strokeLinecap="round" strokeLinejoin="round" d="M3 12a9 9 0 0 1 15.3-6.3M21 12a9 9 0 0 1-15.3 6.3" />
      <path strokeLinecap="round" strokeLinejoin="round" d="M3 6v6h6M21 18v-6h-6" />
    </svg>
  ),
  triggerRca: (
    <svg
      className="w-4 h-4 min-w-4 min-h-4 text-orange-500"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      viewBox="0 0 24 24"
      xmlns="http://www.w3.org/2000/svg"
    >
      <circle cx="12" cy="12" r="10" />
      <circle cx="12" cy="12" r="6" />
      <circle cx="12" cy="12" r="2" />
      <line x1="12" y1="2" x2="12" y2="6" />
      <line x1="12" y1="18" x2="12" y2="22" />
      <line x1="2" y1="12" x2="6" y2="12" />
      <line x1="18" y1="12" x2="22" y2="12" />
    </svg>
  ),
  triggerAction: (
    <svg
      className="w-4 h-4 min-w-4 min-h-4 text-blue-500"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      viewBox="0 0 24 24"
      xmlns="http://www.w3.org/2000/svg"
    >
      <rect width="8" height="8" x="3" y="3" rx="2" />
      <path d="M7 11v4a2 2 0 0 0 2 2h4" />
      <rect width="8" height="8" x="13" y="13" rx="2" />
    </svg>
  ),
  github: <GitHubLogo />,
  default: (
    <span className="text-green-600 dark:text-green-400 select-none font-bold">$</span>
  )
}

/** Tool names exposed by the built-in GitHub MCP server, as `mcp_<name>`. */
const GITHUB_MCP_TOOLS = new Set([
  'search_repositories', 'create_repository', 'get_repository', 'list_repositories',
  'get_file_contents', 'create_or_update_file', 'push_files', 'create_issue',
  'get_issue', 'list_issues', 'update_issue', 'add_issue_comment',
  'create_pull_request', 'list_pull_requests', 'get_pull_request',
  'create_pull_request_review', 'merge_pull_request', 'get_pull_request_files',
  'get_pull_request_status', 'update_pull_request_branch', 'get_pull_request_comments',
  'get_pull_request_reviews', 'create_release', 'fork_repository', 'create_branch',
  'list_commits', 'search_code', 'search_issues', 'search_users',
])

const getLogoForCommand = (command: string | any, toolName: string, provider?: string): keyof typeof logos => {
  const cmd = (typeof command === 'string' ? command : String(command || '')).toLowerCase().trim()
  const tool = toolName.toLowerCase()
  const prov = (provider || '').toLowerCase()

  // Tailscale - check provider prop (cloud_exec passes provider)
  if (prov === 'tailscale' || tool.includes('tailscale') || cmd.includes('tailscale')) {
    return 'tailscale'
  }

  // Fly.io - check provider prop (cloud_exec passes provider)
  if (prov === 'flyio' || tool.includes('flyio') || cmd.startsWith('fly ') || cmd.startsWith('flyctl ')) {
    return 'flyio'
  }

  // Oracle Cloud: match the CLI as the first word only; includes('oci') would match "associate".
  if (prov === 'oci' || cmd === 'oci' || cmd.startsWith('oci ')) {
    return 'oci'
  }

  // Load skill tool
  if (tool === 'load_skill') {
    return 'loadSkill'
  }

  // Web search tool
  if (tool === 'web_search') {
    return 'web'
  }

  // Memory tools
  if (tool === 'list_memories' || tool === 'read_memory' || tool === 'write_memory'
      || tool === 'append_to_memory' || tool === 'edit_memory' || tool === 'grep_memories') {
    return 'knowledgeBase'
  }

  // RCA context updates
  if (tool === 'rca_context_update') {
    return 'rcaUpdate'
  }

  // Splunk tools
  if (tool.includes('splunk') || tool === 'search_splunk' || tool === 'list_splunk_indexes' || tool === 'list_splunk_sourcetypes') {
    return 'splunk'
  }

  // Elastic tools
  if (tool.startsWith('elastic_')) {
    return 'elastic'
  }

  // CloudBees tools
  if (tool.includes('cloudbees')) {
    return 'cloudbees'
  }

  // Spinnaker tools
  if (tool.includes('spinnaker')) {
    return 'spinnaker'
  }

  // Jenkins tools
  if (tool.includes('jenkins')) {
    return 'jenkins'
  }

  // Coroot tools
  if (tool.includes('coroot')) {
    return 'coroot'
  }

  if (tool.includes('rabbitmq')) {
    return 'rabbitmq'
  }

  if (tool.startsWith('redis_')) {
    return 'redis'
  }

  if (tool.startsWith('sqlserver_')) {
    return 'sqlserver'
  }

  if (tool.includes('dynatrace') || tool === 'query_dynatrace') {
    return 'dynatrace'
  }

  // Datadog tools
  if (tool.includes('datadog') || tool === 'query_datadog') {
    return 'datadog'
  }

  // New Relic tools
  if (tool.includes('newrelic') || tool === 'query_newrelic') {
    return 'newrelic'
  }

  // ThousandEyes tools
  if (tool.includes('thousandeyes')) {
    return 'thousandeyes'
  }

  // Railway tools
  if (tool.startsWith('railway_')) {
    return 'railway'
  }

  // Cloudflare tools
  if (tool.includes('cloudflare')) {
    return 'cloudflare'
  }

  // Bitbucket tools
  if (tool.startsWith('bitbucket_')) {
    return 'bitbucket'
  }

  // GitLab tools
  if (tool === 'gitlab' || tool.startsWith('gitlab_')) {
    return 'gitlab'
  }

  // SharePoint tools
  if (tool.startsWith('sharepoint_')) {
    return 'sharepoint'
  }

  // Jira tools
  if (tool.startsWith('jira_') || tool === 'jira') {
    return 'jira'
  }

  // Confluence tools
  if (tool.startsWith('confluence_') || tool === 'confluence') {
    return 'confluence'
  }

  // Notion tools
  if (tool.startsWith('notion_') || tool === 'notion') {
    return 'notion'
  }

  // OpsGenie / JSM Operations tools
  if (tool === 'query_opsgenie' || tool.includes('opsgenie')) {
    return 'opsgenie'
  }

  // incident.io tools
  if (tool.includes('incidentio')) {
    return 'incidentio'
  }

  // ServiceNow tools
  if (tool === 'list_servicenow_incidents' || tool === 'get_servicenow_incident' || tool.includes('servicenow')) {
    return 'servicenow'
  }

  // Slack tools
  if (tool.includes('slack') || tool === 'get_channel_history' || tool === 'get_thread_replies') {
    return 'slack'
  }

  // Postmortem tools
  if (tool === 'get_postmortem' || tool === 'save_postmortem' || tool.includes('postmortem')) {
    return 'postmortem'
  }

  // IAC tools
  if (tool.includes('iac') || tool.includes('terraform')) {
    return 'terraform'
  }

  // Cloud provider CLIs
  if (cmd.startsWith('az ') || cmd.includes('azure')) {
    return 'azure'
  }
  if (cmd.startsWith('gcloud ') || cmd.startsWith('gsutil ') || cmd.startsWith('bq ')) {
    return 'gcp'
  }
  if (cmd.startsWith('aws ')) {
    return 'aws'
  }
  if (cmd.startsWith('ovhcloud ') || cmd.includes('ovh')) {
    return 'ovh'
  }
  if (cmd.startsWith('scw ') || cmd.includes('scaleway')) {
    return 'scaleway'
  }

  // Container and orchestration tools
  if (cmd.startsWith('kubectl ') || cmd.includes('k8s')) {
    return 'kubernetes'
  }
  if (cmd.startsWith('docker ')) {
    return 'docker'
  }
  if (cmd.startsWith('helm ')) {
    return 'helm'
  }

  // Version control
  if (cmd.startsWith('git ')) {
    return 'git'
  }

  // AWS MCP tools - detect AWS MCP tools
  const isAwsMcpTool = (
    tool.includes('mcp_call_aws') ||
    tool.includes('mcp_suggest_aws_commands') ||
    tool.includes('call_aws') ||  // Fallback for old format
    tool.includes('suggest_aws_commands') ||  // Fallback for old format
    // Also check command for AWS-related keywords
    (cmd.includes('aws') && (tool.startsWith('mcp_') || cmd.includes('mcp')))
  )
  
  if (isAwsMcpTool) {
    return 'aws'
  }

  // GitHub's MCP server registers its tools as `mcp_<tool>`. Customer-registered
  // MCP servers are namespaced `mcp_<label>_<tool>`, so matching the tool name
  // *exactly* after the prefix is what keeps the two apart -- a substring match
  // gave any custom server exposing a `get_issue` the GitHub logo.
  const isGithubMcpTool = (
    (tool.startsWith('mcp_') && GITHUB_MCP_TOOLS.has(tool.slice(4))) ||
    tool === 'github' ||
    tool === 'github_rca' ||
    // Also check command for GitHub-related keywords
    cmd.toLowerCase().includes('github:')
  )
  
  if (isGithubMcpTool) {
    return 'github'
  }

  if (tool === 'trigger_rca') {
    return 'triggerRca'
  }

  if (tool === 'trigger_action') {
    return 'triggerAction'
  }

  return 'default'
}

const CommandLogo: React.FC<CommandLogoProps> = ({
  command = '',
  toolName = '',
  provider = '',
  className
}) => {
  const logoKey = getLogoForCommand(command, toolName, provider)
  const logo = logos[logoKey]

  // Only apply color styling to the default $ symbol, let actual logos use their natural colors
  const logoClasses = logoKey === 'default' 
    ? "text-green-600 dark:text-green-400 select-none flex items-center"
    : "select-none flex items-center"

  return (
    <span className={cn(logoClasses, className)}>
      {logo}
    </span>
  )
}

export default CommandLogo