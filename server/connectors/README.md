# Aurora Connectors

Backend configuration guides for Aurora connectors.

## Cloud Providers

| Connector | Auth Type | Guide |
|-----------|-----------|-------|
| **GCP** | OAuth 2.0 | [Setup](./gcp_connector/README.md) |
| **AWS** | IAM Role + External ID | [Setup](./aws_connector/README.md) |
| **Azure** | Service Principal | [Setup](./azure_connector/README.md) |
| **OVH** | OAuth 2.0 (multi-region) | [Setup](./ovh_connector/README.md) |
| **Cloudflare** | API Token | [Setup](./cloudflare_connector/README.md) |
| **Oracle Cloud (OCI)** | API signing key (read-only) | [Setup](../../website/docs/integrations/oracle-cloud.md) |

## Source Control & Collaboration

| Connector | Auth Type | Guide |
|-----------|-----------|-------|
| **GitHub** | OAuth App | [Setup](./github_connector/README.md) |
| **Slack** | OAuth 2.0 | [Setup](./slack_connector/README.md) |
| **Microsoft Teams** | Entra OAuth + Bot Framework | [Setup](./teams_connector/README.md) |

## Monitoring & Observability

| Connector | Auth Type | Guide |
|-----------|-----------|-------|
| **PagerDuty** | OAuth / API Token (user-scoped for note writing) | [Setup](./pagerduty_connector/README.md) |
| **Grafana** | Webhook (no key needed) | [Setup](./grafana_connector/README.md) |
| **Datadog** | API Key + App Key | [Setup](./datadog_connector/README.md) |
| **New Relic** | User API Key (NerdGraph) | [Setup](./newrelic_connector/README.md) |
| **Netdata** | API Token | [Setup](./netdata_connector/README.md) |
| **Splunk** | API Token (`search` capability) | [Setup](./splunk_connector/README.md) |
| **Elastic Cloud** | Elasticsearch API key (read-only) | [Setup](./elastic_connector/README.md) |

## Messaging

| Connector | Auth Type | Guide |
|-----------|-----------|-------|
| **RabbitMQ** | Management API user (`monitoring` tag) | [Setup](./rabbitmq_connector/README.md) |

## Data stores

| Connector | Auth Type | Guide |
|-----------|-----------|-------|
| **Redis / Valkey** | Password (optional ACL user) or Microsoft Entra ID | — |

## CI/CD

| Connector | Auth Type | Guide |
|-----------|-----------|-------|
| **Jenkins** | Username + API Token | — |

## Quick Start

1. Create credentials in the provider's console (OAuth app, API keys, etc.)
2. Add environment variables to `.env`
3. Restart Aurora: `make dev`
