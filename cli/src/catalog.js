// Static knowledge about which tools matter for production incidents.
// Only names, ids and relative paths live here; no values of any kind.

const tool = (id, bins, category, label, versionArgs) =>
  versionArgs ? { id, bins, category, label, versionArgs } : { id, bins, category, label };

export const TOOLS = [
  // cloud
  tool('aws', ['aws'], 'cloud', 'AWS CLI'),
  tool('gcloud', ['gcloud'], 'cloud', 'Google Cloud CLI'),
  tool('az', ['az'], 'cloud', 'Azure CLI'),
  tool('doctl', ['doctl'], 'cloud', 'DigitalOcean CLI', ['version']),
  tool('oci', ['oci'], 'cloud', 'Oracle Cloud CLI'),
  tool('ibmcloud', ['ibmcloud'], 'cloud', 'IBM Cloud CLI'),
  tool('scw', ['scw'], 'cloud', 'Scaleway CLI', ['version']),
  tool('ovhcloud', ['ovhcloud'], 'cloud', 'OVHcloud CLI'),
  tool('flyctl', ['fly', 'flyctl'], 'cloud', 'Fly.io CLI', ['version']),
  tool('heroku', ['heroku'], 'cloud', 'Heroku CLI'),
  tool('vercel', ['vercel'], 'cloud', 'Vercel CLI'),
  tool('netlify', ['netlify'], 'cloud', 'Netlify CLI'),
  tool('railway', ['railway'], 'cloud', 'Railway CLI'),
  tool('wrangler', ['wrangler'], 'cloud', 'Cloudflare Wrangler'),
  tool('linode-cli', ['linode-cli'], 'cloud', 'Linode CLI'),
  tool('hcloud', ['hcloud'], 'cloud', 'Hetzner Cloud CLI', ['version']),

  // kubernetes and containers
  tool('kubectl', ['kubectl'], 'kubernetes', 'kubectl', ['version', '--client']),
  tool('helm', ['helm'], 'kubernetes', 'Helm', ['version', '--short']),
  tool('oc', ['oc'], 'kubernetes', 'OpenShift CLI', ['version', '--client']),
  tool('k9s', ['k9s'], 'kubernetes', 'k9s', ['version', '--short']),
  tool('stern', ['stern'], 'kubernetes', 'stern'),
  tool('kubectx', ['kubectx'], 'kubernetes', 'kubectx', ['--help']),
  tool('eksctl', ['eksctl'], 'kubernetes', 'eksctl', ['version']),
  tool('argocd', ['argocd'], 'kubernetes', 'Argo CD CLI', ['version', '--client']),
  tool('flux', ['flux'], 'kubernetes', 'Flux CLI'),
  tool('istioctl', ['istioctl'], 'kubernetes', 'istioctl', ['version', '--remote=false']),
  tool('linkerd', ['linkerd'], 'kubernetes', 'Linkerd CLI', ['version', '--client']),
  tool('docker', ['docker'], 'kubernetes', 'Docker'),
  tool('podman', ['podman'], 'kubernetes', 'Podman'),
  tool('nomad', ['nomad'], 'kubernetes', 'Nomad', ['-version']),

  // source code and CI
  tool('gh', ['gh'], 'code', 'GitHub CLI'),
  tool('glab', ['glab'], 'code', 'GitLab CLI'),
  tool('circleci', ['circleci'], 'code', 'CircleCI CLI', ['version']),
  tool('bk', ['bk'], 'code', 'Buildkite CLI', ['version']),
  tool('jenkins-cli', ['jenkins-cli'], 'code', 'Jenkins CLI', ['version']),
  tool('git', ['git'], 'code', 'Git'),

  // observability
  tool('datadog', ['pup', 'dog', 'datadog-ci'], 'observability', 'Datadog CLI'),
  tool('newrelic', ['newrelic'], 'observability', 'New Relic CLI'),
  tool('sentry', ['sentry-cli'], 'observability', 'Sentry CLI'),
  tool('loki', ['logcli'], 'observability', 'Grafana Loki logcli'),
  tool('prometheus', ['promtool', 'amtool'], 'observability', 'Prometheus tooling'),
  tool('grafana', ['gcx'], 'observability', 'Grafana CLI'),
  tool('splunk', ['splunk'], 'observability', 'Splunk CLI'),
  tool('axiom', ['axiom'], 'observability', 'Axiom CLI'),
  tool('honeycomb', ['honeycomb', 'hny'], 'observability', 'Honeycomb CLI'),
  tool('dynatrace', ['dtctl'], 'observability', 'Dynatrace CLI'),
  tool('elastic', ['ecctl'], 'observability', 'Elastic Cloud CLI', ['version']),
  tool('coralogix', ['cx'], 'observability', 'Coralogix CLI'),

  // on-call and incident management
  tool('pagerduty', ['pd'], 'incident', 'PagerDuty CLI'),
  tool('opsgenie', ['lamp'], 'incident', 'Opsgenie Lamp'),
  tool('rootly', ['rootly'], 'incident', 'Rootly CLI'),
  tool('firehydrant', ['fhcli'], 'incident', 'FireHydrant CLI'),

  // infrastructure as code
  tool('terraform', ['terraform'], 'iac', 'Terraform', ['-version']),
  tool('tofu', ['tofu'], 'iac', 'OpenTofu', ['-version']),
  tool('pulumi', ['pulumi'], 'iac', 'Pulumi', ['version']),
  tool('ansible', ['ansible'], 'iac', 'Ansible'),
  tool('cdk', ['cdk'], 'iac', 'AWS CDK'),
  tool('sam', ['sam'], 'iac', 'AWS SAM CLI'),
  tool('serverless', ['serverless'], 'iac', 'Serverless Framework'),

  // data stores and streams
  tool('psql', ['psql'], 'data', 'PostgreSQL client'),
  tool('mysql', ['mysql'], 'data', 'MySQL client'),
  tool('redis-cli', ['redis-cli'], 'data', 'Redis CLI'),
  tool('mongosh', ['mongosh'], 'data', 'MongoDB Shell'),
  tool('clickhouse-client', ['clickhouse-client', 'clickhouse'], 'data', 'ClickHouse client'),
  tool('snowsql', ['snowsql'], 'data', 'SnowSQL'),
  tool('bq', ['bq'], 'data', 'BigQuery CLI', ['version']),
  tool('cqlsh', ['cqlsh'], 'data', 'Cassandra cqlsh'),
  tool('kcat', ['kcat'], 'data', 'kcat (Kafka)', ['-V']),
  tool('rpk', ['rpk'], 'data', 'Redpanda rpk', ['version']),
  tool('rabbitmqadmin', ['rabbitmqadmin'], 'data', 'RabbitMQ admin'),

  // network and access
  tool('vault', ['vault'], 'network', 'HashiCorp Vault', ['-version']),
  tool('consul', ['consul'], 'network', 'HashiCorp Consul', ['-version']),
  tool('tailscale', ['tailscale'], 'network', 'Tailscale', ['version']),
  tool('cloudflared', ['cloudflared'], 'network', 'cloudflared'),
  tool('ssh', ['ssh'], 'network', 'OpenSSH', ['-V']),
];

// Environment variable NAMES that show a tool is configured. Values are never read.
const envHint = (tool, ...names) => names.map((name) => ({ name, tool }));

export const ENV_HINTS = [
  ...envHint('datadog', 'DD_API_KEY', 'DATADOG_API_KEY', 'DD_APP_KEY'),
  ...envHint('pagerduty', 'PAGERDUTY_TOKEN', 'PD_API_KEY', 'PAGERDUTY_API_KEY'),
  ...envHint('sentry', 'SENTRY_AUTH_TOKEN'),
  ...envHint('newrelic', 'NEW_RELIC_API_KEY', 'NEW_RELIC_USER_KEY'),
  ...envHint('slack', 'SLACK_BOT_TOKEN', 'SLACK_TOKEN'),
  ...envHint('opsgenie', 'OPSGENIE_API_KEY'),
  ...envHint('grafana', 'GRAFANA_TOKEN', 'GRAFANA_API_KEY'),
  ...envHint('honeycomb', 'HONEYCOMB_API_KEY'),
  ...envHint('github', 'GITHUB_TOKEN', 'GH_TOKEN'),
  ...envHint('gitlab', 'GITLAB_TOKEN'),
  ...envHint('cloudflare', 'CLOUDFLARE_API_TOKEN'),
  ...envHint('rollbar', 'ROLLBAR_ACCESS_TOKEN'),
  ...envHint('splunk', 'SPLUNK_TOKEN'),
  ...envHint('incidentio', 'INCIDENT_IO_API_KEY'),
  ...envHint('rootly', 'ROOTLY_API_KEY', 'ROOTLY_API_TOKEN'),
  ...envHint('firehydrant', 'FIREHYDRANT_API_KEY'),
  ...envHint('statuspage', 'STATUSPAGE_API_KEY'),
  ...envHint('linear', 'LINEAR_API_KEY'),
  ...envHint('jira', 'JIRA_API_TOKEN'),
  ...envHint('elastic', 'ELASTIC_API_KEY'),
  ...envHint('dynatrace', 'DYNATRACE_API_TOKEN', 'DT_API_TOKEN'),
  ...envHint('aws', 'AWS_PROFILE', 'AWS_ACCESS_KEY_ID'),
  ...envHint('gcloud', 'GOOGLE_APPLICATION_CREDENTIALS'),
  ...envHint('az', 'AZURE_CLIENT_ID'),
  ...envHint('kubectl', 'KUBECONFIG'),
  ...envHint('vault', 'VAULT_ADDR'),
];

// Paths relative to the home directory. Only existence is checked.
export const CONFIG_HINTS = [
  { path: '.aws/config', tool: 'aws' },
  { path: '.kube/config', tool: 'kubectl' },
  { path: '.config/gh/hosts.yml', tool: 'gh' },
  { path: '.config/gcloud/configurations/config_default', tool: 'gcloud' },
  { path: '.azure/azureProfile.json', tool: 'az' },
  { path: '.sentryclirc', tool: 'sentry' },
  { path: '.config/glab-cli/config.yml', tool: 'glab' },
  { path: '.pd.yml', tool: 'pagerduty' },
  { path: '.newrelic/credentials.json', tool: 'newrelic' },
  { path: '.config/datadog-ci', tool: 'datadog' },
  { path: '.terraform.d/credentials.tfrc.json', tool: 'terraform' },
  { path: '.docker/config.json', tool: 'docker' },
  { path: '.ssh/config', tool: 'ssh' },
  { path: '.config/doctl/config.yaml', tool: 'doctl' },
  { path: '.config/hcloud/cli.toml', tool: 'hcloud' },
  { path: '.fly/config.yml', tool: 'flyctl' },
];

// Matched case-insensitively against an MCP server's NAME. First match wins,
// so more specific patterns come before broader ones.
export const MCP_HINTS = [
  { match: /slack/i, tool: 'slack' },
  { match: /pager[-_ .]?duty/i, tool: 'pagerduty' },
  { match: /sentry/i, tool: 'sentry' },
  { match: /data[-_ .]?dog/i, tool: 'datadog' },
  { match: /grafana/i, tool: 'grafana' },
  { match: /linear/i, tool: 'linear' },
  { match: /confluence/i, tool: 'confluence' },
  { match: /jira|atlassian/i, tool: 'jira' },
  { match: /github/i, tool: 'github' },
  { match: /gitlab/i, tool: 'gitlab' },
  { match: /incident/i, tool: 'incidentio' },
  { match: /rootly/i, tool: 'rootly' },
  { match: /ops[-_ .]?genie/i, tool: 'opsgenie' },
  { match: /new[-_ .]?relic/i, tool: 'newrelic' },
  { match: /honeycomb/i, tool: 'honeycomb' },
  { match: /cloudflare/i, tool: 'cloudflare' },
  { match: /aws|amazon/i, tool: 'aws' },
  { match: /\bgcp\b|google[-_ .]?cloud/i, tool: 'gcloud' },
  { match: /azure/i, tool: 'az' },
  { match: /kubernetes|k8s/i, tool: 'kubectl' },
  { match: /notion/i, tool: 'notion' },
  { match: /status[-_ .]?page/i, tool: 'statuspage' },
  { match: /splunk/i, tool: 'splunk' },
  { match: /elastic/i, tool: 'elastic' },
  { match: /dynatrace/i, tool: 'dynatrace' },
  { match: /axiom/i, tool: 'axiom' },
  { match: /vercel/i, tool: 'vercel' },
  { match: /supabase/i, tool: 'supabase' },
  { match: /postgres/i, tool: 'postgres' },
];

// Checks against the repo root only. A hint fires when any of these is true:
//   names: the root contains an entry with exactly this name
//   exts:  the root contains an entry ending in this extension
//   paths: this path (relative to the root) exists
export const REPO_HINTS = [
  { hint: 'terraform', exts: ['.tf'], names: ['terraform'] },
  { hint: 'helm', names: ['Chart.yaml', 'charts', 'helm'] },
  { hint: 'kubernetes', names: ['k8s', 'kubernetes', 'manifests'] },
  { hint: 'docker', names: ['Dockerfile', 'docker-compose.yml', 'docker-compose.yaml', 'compose.yaml'] },
  { hint: 'github-actions', paths: ['.github/workflows'] },
  { hint: 'gitlab-ci', names: ['.gitlab-ci.yml'] },
  { hint: 'circleci', names: ['.circleci'] },
  { hint: 'jenkins', names: ['Jenkinsfile'] },
  { hint: 'serverless', names: ['serverless.yml'] },
  { hint: 'pulumi', names: ['Pulumi.yaml'] },
];
