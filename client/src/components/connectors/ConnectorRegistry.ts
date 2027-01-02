import { Laptop, MessageSquare, Plug, Server } from "lucide-react";
import { isOvhEnabled, isSharePointEnabled, isSpinnakerEnabled, isNotionEnabled, isCloudBeesEnabled } from "@/lib/feature-flags";
import type { ConnectorConfig } from "./types";

class ConnectorRegistry {
  private connectors: Map<string, ConnectorConfig> = new Map();

  constructor() {
    this.registerDefaultConnectors();
  }

  private registerDefaultConnectors() {
    this.register({
      id: "grafana",
      name: "Grafana",
      description: "Monitor your infrastructure and receive real-time alerts from Grafana dashboards. Connect your Grafana instance to get instant notifications and insights.",
      iconPath: "/grafana.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/grafana/auth",
      storageKey: "isGrafanaConnected",
      alertsPath: "/grafana/alerts",
      alertsLabel: "View Alerts",
    });

    this.register({
      id: "datadog",
      name: "Datadog",
      description: "Bring Datadog logs, metrics, and monitor alerts into Aurora. Connect with your Datadog service account to centralize observability insights.",
      iconPath: "/datadog.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/datadog/auth",
      storageKey: "isDatadogConnected",
      alertsPath: "/datadog/events",
      alertsLabel: "View Events",
      useCustomConnection: true,
    });

    this.register({
      id: "netdata",
      name: "Netdata",
      description: "Real-time infrastructure monitoring with Netdata Cloud. Receive alerts and monitor system metrics across all your nodes.",
      iconPath: "/netdata.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/netdata/auth",
      storageKey: "isNetdataConnected",
      alertsPath: "/netdata/alerts",
      alertsLabel: "View Alerts",
    });

    this.register({
      id: "splunk",
      name: "Splunk",
      description: "Connect to Splunk Cloud or Enterprise for log analytics, search, and security monitoring.",
      iconPath: "/splunk.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/splunk/auth",
      storageKey: "isSplunkConnected",
      alertsPath: "/splunk/alerts",
      alertsLabel: "View Alerts",
    });

    this.register({
      id: "elastic",
      name: "Elastic Cloud",
      description: "Connect Elasticsearch and Kibana (Elastic Cloud Hosted, Serverless, or self-managed) to search logs, read Kibana alerts, and turn alert rules into Aurora incidents.",
      iconPath: "/elastic.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/elastic/auth",
      storageKey: "isElasticConnected",
      alertsPath: "/elastic/alerts",
      alertsLabel: "View Alerts",
    });

    this.register({
        id: "dynatrace",
        name: "Dynatrace",
        description: "Connect to Dynatrace for full-stack observability. Receive problem notifications and query metrics, logs, and entities for root cause analysis.",
        iconPath: "/dynatrace.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Monitoring",
        path: "/dynatrace/auth",
        storageKey: "isDynatraceConnected",
        alertsPath: "/dynatrace/alerts",
        alertsLabel: "View Problems",
      });

    this.register({
      id: "gcpmonitoring",
      name: "Google Cloud Monitoring",
      description: "Receive Google Cloud Monitoring alerting-policy incidents by webhook. Aurora investigates each one and resolves it when Cloud Monitoring closes it.",
      iconPath: "/google-cloud-svgrepo-com.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/gcpmonitoring/auth",
      storageKey: "isGcpMonitoringConnected",
    });

    this.register({
      id: "ocimonitoring",
      name: "Oracle Cloud Monitoring",
      description: "Receive Oracle Cloud alarms and events through a Notifications subscription. Aurora investigates each one and resolves an alarm's incident when it returns to OK.",
      iconPath: "/oci.png",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/ocimonitoring/auth",
      storageKey: "isOciMonitoringConnected",
    });

    this.register({
      id: "vercel",
      name: "Vercel",
      description: "Receive Vercel alerts by signed webhook. Aurora opens an incident for each alert and investigates it.",
      iconPath: "/vercel.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/vercel/auth",
      storageKey: "isVercelConnected",
    });

    this.register({
      id: "railway",
      name: "Railway",
      description: "Receive Railway deployment, monitor and volume events by webhook. Aurora investigates crashed deployments and resource alerts.",
      iconPath: "/railway.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/railway/auth",
      storageKey: "isRailwayConnected",
    });

    this.register({
      id: "rootly",
      name: "Rootly",
      description: "Receive Rootly incidents by signed webhook. Aurora investigates each one and resolves it when it is resolved in Rootly.",
      iconPath: "/rootly.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Incident Management",
      path: "/rootly/auth",
      storageKey: "isRootlyConnected",
    });

    this.register({
      id: "coroot",
      name: "Coroot",
      description: "Connect Coroot for full-stack observability: metrics, logs, traces, incidents, service maps, and profiling.",
      iconPath: "/coroot.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/coroot/auth",
      storageKey: "isCorootConnected",
    });

    this.register({
      id: "newrelic",
      name: "New Relic",
      description: "Full-stack observability with New Relic. Query metrics, logs, traces, and alert issues via NerdGraph for automated root cause analysis.",
      iconPath: "/newrelic.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/newrelic/auth",
      storageKey: "isNewRelicConnected",
      useCustomConnection: true,
    });

    this.register({
      id: "sentry",
      name: "Sentry",
      description: "Connect Sentry to ingest issue and error alerts and query full stacktraces and breadcrumbs for automated root cause analysis.",
      iconPath: "/sentry.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/sentry/auth",
      storageKey: "isSentryConnected",
      useCustomConnection: true,
    });

    this.register({
        id: "thousandeyes",
        name: "ThousandEyes",
        description: "Connect Cisco ThousandEyes for network intelligence: tests, alerts, path visualization, BGP monitoring, and Internet Insights outage detection.",
        iconPath: "/thousandeyes.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Monitoring",
        path: "/thousandeyes/auth",
        storageKey: "isThousandEyesConnected",
      });

    this.register({
      id: "cloudwatch",
      name: "CloudWatch",
      description: "Receive Amazon CloudWatch alarm notifications via SNS webhooks. Alarm state changes automatically create incidents and trigger root cause analysis.",
      iconPath: "/aws.ico",
      iconBgColor: "bg-white dark:bg-white",
      category: "Monitoring",
      path: "/aws/onboarding",
      storageKey: "isCloudWatchConnected",
    });

    this.register({
      id: "pagerduty",
      name: "PagerDuty",
      description: "Connect PagerDuty to receive incident alerts and manage on-call schedules. Integrate with your PagerDuty account for real-time incident management.",
      iconPath: "/pagerduty.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Incident Management",
      path: "/pagerduty/auth",
      storageKey: "isPagerDutyConnected",
    });

    this.register({
      id: "opsgenie",
      name: "OpsGenie / JSM",
      description: "Connect OpsGenie or Jira Service Management for alert tracking and on-call schedules",
      iconPath: "/opsgenie.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Incident Management",
      path: "/opsgenie/auth",
      storageKey: "isOpsGenieConnected",
    });

    this.register({
        id: "incidentio",
        name: "incident.io",
        description: "Connect incident.io for real-time incident lifecycle tracking. Receive webhook events, run RCA on incidents and alerts (with customizable severity filtering), and post RCA results back automatically.",
        iconPath: "/incidentio.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Incident Management",
        path: "/incident-io/auth",
        storageKey: "isIncidentIoConnected",
        alertsPath: "/incident-io/incidents",
        alertsLabel: "View Incidents",
      });

    this.register({
        id: "servicenow",
        name: "ServiceNow",
        description: "Investigate ServiceNow incidents automatically and post the root cause back as a work note",
        iconPath: "/servicenow.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Incident Management",
        path: "/servicenow/auth",
        storageKey: "isServiceNowConnected",
      });

    this.register({
        id: "bigpanda",
        name: "BigPanda",
        description: "Connect BigPanda for AIOps incident correlation. Receive pre-correlated incident clusters with enriched metadata for improved root cause analysis.",
        iconPath: "/bigpanda.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Incident Management",
        path: "/bigpanda/auth",
        storageKey: "isBigPandaConnected",
      });

    this.register({
      id: "confluence",
      name: "Confluence",
      description: "Fetch runbooks and documentation from Confluence pages to automate incident response workflows.",
      iconPath: "/confluence.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Documentation",
      path: "/confluence/connect",
      storageKey: "isConfluenceConnected",
    });

    this.register({
      id: "jira",
      name: "Jira",
      description: "Search issues, track incidents, and export postmortem action items as tracked Jira work.",
      iconPath: "/jira.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Documentation",
      path: "/jira/connect",
      storageKey: "isJiraConnected",
    });

    if (isSharePointEnabled()) {
      this.register({
        id: "sharepoint",
        name: "SharePoint",
        description: "Fetch documents, site pages, and search across SharePoint Online sites to automate incident response workflows.",
        iconPath: "/sharepoint.png",
        iconBgColor: "bg-white dark:bg-white",
        category: "Documentation",
        path: "/sharepoint/connect",
        storageKey: "isSharePointConnected",
      });
    }

    if (isNotionEnabled()) {
      this.register({
        id: "notion",
        name: "Notion",
        description: "Export postmortems, search workspace docs, and let Aurora create runbooks and action-item rows in your Notion workspace.",
        iconPath: "/notion.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Documentation",
        path: "/notion/connect",
        storageKey: "isNotionConnected",
      });
    }

    this.register({
      id: "kubectl",
      name: "Kubernetes",
      description: "Deploy the Aurora agent into your Kubernetes cluster so Aurora can perform root cause analysis investigations securely.",
      iconPath: "/kubernetes-svgrepo-com.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      path: "/kubectl/manage",
      storageKey: "isKubectlConnected",
    });

    this.register({
      id: "laptop",
      name: "Laptops",
      description: "Let Aurora run read-only commands with the logins already on an engineer's laptop. A laptop serves its owner only, unless the owner shares it with the organization.",
      icon: Laptop,
      iconBgColor: "bg-muted",
      category: "Infrastructure",
      path: "/laptop",
      storageKey: "isLaptopConnected",
      useCustomConnection: true,
    });

    this.register({
      id: "mcp",
      name: "Custom MCP Servers",
      description: "Register your own MCP servers so Aurora can query systems it has no built-in connector for. Aurora discovers their tools and uses them during investigations.",
      icon: Plug,
      iconBgColor: "bg-muted",
      category: "Infrastructure",
      path: "/mcp/auth",
      storageKey: "isMcpConnected",
      useCustomConnection: true,
    });

    this.register({
      id: "github",
      name: "GitHub",
      description: "Integrate with GitHub to manage repositories, track issues, and automate workflows. Connect your GitHub account to enable seamless code collaboration.",
      iconPath: "/github-mark.svg",
      iconClassName: "dark:invert",
      iconBgColor: "bg-gray-200 dark:bg-gray-800",
      category: "Development",
      useCustomConnection: true,
    });

    this.register({
      id: "gitlab",
      name: "GitLab",
      description: "Connect to GitLab to investigate code changes, pipelines, merge requests, and manage fixes during incident response.",
      iconPath: "/gitlab.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Development",
      useCustomConnection: true,
    });

    this.register({
        id: "bitbucket",
        name: "Bitbucket",
        description: "Connect to Bitbucket Cloud to browse workspaces, manage repositories, track pull requests, and collaborate on code.",
        iconPath: "/bitbucket.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Development",
        useCustomConnection: true,
        storageKey: "isBitbucketConnected",
      });

    this.register({
        id: "slack",
        name: "Slack",
        description: "Receive alerts and notifications directly in your Slack workspace. Connect your Slack workspace to get real-time updates and interact with Aurora.",
        iconPath: "/slack.png",
        iconBgColor: "bg-white dark:bg-white",
        category: "Communication",
        storageKey: "isSlackConnected",
        useCustomConnection: true,
      });

    this.register({
        id: "teams",
        name: "Microsoft Teams",
        description:
          "Install the Aurora Teams app in each team, then connect your Microsoft tenant in Aurora for @mentions, routing, and incident updates.",
        iconPath: "/microsoft-teams.svg",
        iconBgColor: "bg-muted",
        category: "Communication",
        storageKey: "isTeamsConnected",
        useCustomConnection: true,
      });

    this.register({
        id: "google_chat",
        name: "Google Chat",
        description: "Receive alerts and notifications directly in Google Chat. Connect your Google Workspace to get real-time updates and interact with Aurora.",
        iconPath: "/google-chat.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Communication",
        storageKey: "isGoogleChatConnected",
        useCustomConnection: true,
      });

    this.register({
        id: "text",
        name: "Text Messages",
        description: "Get a text when Aurora finishes investigating an incident, and text it questions back. Add your phone number and confirm it by texting a code to Aurora.",
        icon: MessageSquare,
        iconBgColor: "bg-muted",
        category: "Communication",
        path: "/text-messages",
        storageKey: "isTextConnected",
      });

    // Cloud Providers (now under Infrastructure category)
    this.register({
      id: "gcp",
      name: "Google Cloud",
      description: "Connect to Google Cloud Platform to manage cloud resources, monitor services, and deploy applications across your GCP infrastructure.",
      iconPath: "/google-cloud-svgrepo-com.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      storageKey: "isGCPConnected",
      useCustomConnection: true,
    });

    this.register({
      id: "azure",
      name: "Azure",
      description: "Connect to Microsoft Azure to manage cloud resources, monitor services, and deploy applications across your Azure infrastructure.",
      iconPath: "/azure.ico",
      iconBgColor: "bg-muted",
      category: "Infrastructure",
      path: "/azure/auth",
      storageKey: "isAzureConnected",
      useCustomConnection: true,
    });

    this.register({
      id: "aws",
      name: "AWS",
      description: "Connect to Amazon Web Services to manage cloud resources, monitor services, and deploy applications across your AWS infrastructure.",
      iconPath: "/aws.ico",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      path: "/aws/onboarding",
      storageKey: "isAWSConnected",
      useCustomConnection: true,
    });

    if (isOvhEnabled()) {
      this.register({
        id: "ovh",
        name: "OVH Cloud",
        description: "Connect to OVH Cloud to manage your Public Cloud projects, monitor resources, and deploy applications across OVH infrastructure.",
        iconPath: "/ovh.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "Infrastructure",
        path: "/ovh/onboarding",
        storageKey: "isOVHConnected",
        useCustomConnection: true,
      });
    }

    this.register({
      id: "scaleway",
      name: "Scaleway",
      description: "Connect to Scaleway to manage cloud resources, monitor services, and deploy applications across your Scaleway infrastructure.",
      iconPath: "/scaleway.svg",
      iconBgColor: "bg-muted",
      category: "Infrastructure",
      path: "/scaleway/onboarding",
      storageKey: "isScalewayConnected",
      useCustomConnection: true,
    });

    this.register({
      id: "oci",
      name: "Oracle Cloud",
      description: "Connect Oracle Cloud Infrastructure (OCI) with an API signing key so Aurora can inspect your tenancy's resources during investigations, including those of Oracle Cloud Monitoring alarms. Read-only.",
      iconPath: "/oci.png",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      path: "/oci/onboarding",
      storageKey: "isOCIConnected",
      useCustomConnection: true,
    });

    this.register({
      id: "tailscale",
      name: "Tailscale",
      description: "Connect to Tailscale to manage your private network, access resources securely, and configure networking across your infrastructure.",
      iconPath: "/tailscale.svg",
      iconBgColor: "bg-muted",
      category: "Networking",
      path: "/tailscale/onboarding",
      storageKey: "isTailscaleConnected",
    });

    this.register({
      id: "cloudflare",
      name: "Cloudflare",
      description: "Connect to Cloudflare for DNS management, cache purging, WAF & firewall rules, traffic analytics, Workers monitoring, and load balancer control.",
      iconPath: "/cloudflare.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      path: "/cloudflare/auth",
      storageKey: "isCloudflareConnected",
    });

    this.register({
      id: "flyio",
      name: "Fly.io",
      description: "Connect to Fly.io for application monitoring, machine lifecycle management, metrics, logs, and incident remediation across your org.",
      iconPath: "/flyio.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      path: "/flyio/auth",
      storageKey: "isFlyioConnected",
    });

    this.register({
      id: "onprem",
      name: "Instances SSH Access",
      description: "Manage SSH keys and configure virtual machines for on-premises and cloud infrastructure access.",
      icon: Server,
      iconColor: "text-foreground",
      iconBgColor: "bg-muted",
      category: "Infrastructure",
      path: "/vm-config",
      storageKey: "isOnPremConnected",
    });

    this.register({
      id: "rabbitmq",
      name: "RabbitMQ",
      description: "Connect a RabbitMQ management API to inspect queue depth, consumers, node alarms, and connections during root cause analysis.",
      iconPath: "/rabbitmq.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      path: "/rabbitmq/auth",
      storageKey: "isRabbitMQConnected",
    });

    this.register({
      id: "sqlserver",
      name: "SQL Server",
      description: "Let a team run the SQL Server queries an admin approved, from chat or Slack, with a time limit, a row limit and a log of every run.",
      iconPath: "/sqlserver.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      path: "/sqlserver/auth",
      storageKey: "isSQLServerConnected",
    });

    this.register({
      id: "redis",
      name: "Redis",
      description: "Look inside a Redis instance during an investigation (ElastiCache, MemoryDB, Azure or self-hosted): memory, evictions, slow commands, clients and key sizes. Read-only.",
      iconPath: "/redis.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "Infrastructure",
      path: "/redis/auth",
      storageKey: "isRedisConnected",
    });

    this.register({
      id: "jenkins",
      name: "Jenkins",
      description: "Connect to Jenkins to view jobs, builds, pipeline status, and build agents. Read-only access to your CI/CD server.",
      iconPath: "/jenkins.svg",
      iconBgColor: "bg-white dark:bg-white",
      category: "CI/CD",
      path: "/jenkins/auth",
      storageKey: "isJenkinsConnected",
    });

    if (isCloudBeesEnabled()) {
      this.register({
        id: "cloudbees",
        name: "CloudBees CI",
        description: "Connect to CloudBees CI to view jobs, builds, pipeline status, and build agents. Enterprise Jenkins with Operations Center support.",
        iconPath: "/cloudbees.svg",
        iconBgColor: "bg-muted",
        category: "CI/CD",
        path: "/cloudbees/auth",
        storageKey: "isCloudBeesConnected",
      });
    }

    if (isSpinnakerEnabled()) {
      this.register({
        id: "spinnaker",
        name: "Spinnaker",
        description: "Connect to Spinnaker for deployment pipeline visibility, application health monitoring, and automated incident correlation with CD events.",
        iconPath: "/spinnaker.svg",
        iconBgColor: "bg-white dark:bg-white",
        category: "CI/CD",
        path: "/spinnaker/auth",
        storageKey: "isSpinnakerConnected",
      });
    }
  }

  register(connector: ConnectorConfig): void {
    this.connectors.set(connector.id, connector);
  }

  get(id: string): ConnectorConfig | undefined {
    return this.connectors.get(id);
  }

  getAll(): ConnectorConfig[] {
    return Array.from(this.connectors.values());
  }

  getByCategory(category: string): ConnectorConfig[] {
    return this.getAll().filter(c => c.category === category);
  }
}

export const connectorRegistry = new ConnectorRegistry();
