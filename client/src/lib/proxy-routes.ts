// Only these operations may receive service credentials through a catch-all
// browser route. Webhooks and OAuth callbacks have their own authentication.
type Methods = Partial<Record<'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE', readonly string[]>>;

const channelRoutes: Methods = {
  GET: ['', 'card-channel'],
  POST: ['refresh', 'activate', ':channel/dismiss', ':channel/restore', 'metadata/generate'],
  PUT: ['card-channel', ':channel/metadata'],
  DELETE: [''],
};
const connectionRoutes: Methods = { GET: ['status'], POST: ['connect', 'disconnect'], DELETE: ['disconnect'] };

const routes = {
  '/aws': {
    GET: ['env/check', 'setup-role', 'setup-role-ps1', 'cloudwatch/status', 'cloudwatch/webhook-url'],
    POST: ['cloudwatch/connect', 'cloudwatch/disconnect'], DELETE: ['cloudwatch/disconnect'],
  },
  '/users': { GET: [':user/workspaces'], POST: [':user/workspaces'] },
  '/workspaces': {
    GET: [':workspace/aws/links', ':workspace/aws/status', ':workspace/aws/accounts',
      ':workspace/aws/accounts/inactive', ':workspace/aws/cfn-template', ':workspace/aws/cfn-quickcreate'],
    POST: [':workspace/aws/role', ':workspace/aws/cleanup', ':workspace/aws/accounts/bulk',
      ':workspace/aws/accounts/:account/reconnect'],
    DELETE: [':workspace/aws/accounts/:account'],
  },
  '/azure': { GET: ['setup-script', 'setup-script-ps1', 'fetch_data', 'clusters'], POST: ['login'] },
  '/cloudflare_api/cloudflare': { GET: ['status', 'zones'], POST: ['connect', 'disconnect', 'zones'] },
  '/gitlab': {
    GET: ['status', 'repo-selections'], POST: ['connect', 'disconnect', 'repo-metadata/generate'],
    PUT: ['repo-selections/*/metadata'],
  },
  '/bitbucket': {
    GET: ['status', 'workspaces', 'projects/:workspace', 'repos/:workspace', 'branches/:workspace/:repo',
      'pull-requests/:workspace/:repo', 'issues/:workspace/:repo', 'workspace-selection',
      'repo-selections/change-gating/jobs/:task'],
    POST: ['login', 'disconnect', 'workspace-selection', 'repo-metadata/generate', 'repo-selections/*/change-gating/verify'],
    PUT: ['workspace-selection', 'repo-selections/change-gating', 'repo-selections/*/change-gating', 'repo-metadata/*'],
    DELETE: ['workspace-selection'],
  },
  '/flyio_api/flyio': { GET: ['status'], POST: ['connect'], DELETE: ['disconnect'] },
  '/ovh_api/ovh': {
    GET: ['status', 'projects', 'instances', 'root-project', 'onboarding/validate'],
    POST: ['disconnect', 'oauth2/initiate', 'oauth2/refresh', 'projects', 'instances/:instance/ssh-keys',
      'root-project', 'onboarding/grant-access'],
    DELETE: ['instances/:instance/ssh-keys'],
  },
  '/scaleway_api/scaleway': {
    GET: ['status', 'projects', 'root-project', 'instances'],
    POST: ['connect', 'disconnect', 'projects', 'root-project', 'instances/:server/ssh-keys'],
    DELETE: ['instances/:server/ssh-keys'],
  },
  '/api/kubeconfig': { GET: ['clusters'], POST: ['upload'], DELETE: [':cluster'] },
  '/api/memory': {
    GET: ['entries', 'entries/:entry', 'platform/:platform', 'jira', 'servicenow'],
    POST: ['entries', 'upload'], PUT: ['entries/:entry'], DELETE: ['entries/:entry'],
  },
  '/api/rca-emails': { GET: [''], POST: ['add', 'verify', 'resend', ':int/toggle'], DELETE: [':int'] },
  '/api/rca-phones': { GET: [''], POST: ['add', 'timezone', ':int/code', ':int/toggle'], DELETE: [':int'] },
  '/api/onboarding': { POST: ['complete'] },
  '/api/org/teams': { GET: [''], POST: [''], PUT: ['membership', ':team'], DELETE: [':team'] },
  '/api/org/connector-access': { GET: [''], PUT: ['', '*'] },
  '/mcp/servers': {
    GET: [''], POST: ['', 'detect', 'oauth/start', 'oauth/complete', ':label/refresh'],
    PATCH: [':label/tools/:tool'], DELETE: [':label'],
  },
  '/slack/channels': channelRoutes,
  '/teams/channels': channelRoutes,
  '/coroot': connectionRoutes,
  '/thousandeyes': connectionRoutes,
  '/rabbitmq': connectionRoutes,
  '/spinnaker': {
    GET: ['status', 'applications', 'applications/:app/pipelines', 'applications/:app/pipeline-configs',
      'applications/:app/health', 'webhook-url', 'deployments', 'rca-settings'],
    POST: ['connect', 'disconnect', 'applications/:app/pipelines/:pipeline/trigger'],
    PUT: ['rca-settings'], DELETE: ['disconnect'],
  },
} satisfies Record<string, Methods>;

export type ProxyBase = keyof typeof routes;

export function isSafePathSegment(value: string): boolean {
  return value !== '' && value !== '.' && value !== '..' &&
    !/[\/\\?#\p{Cc}\p{Cs}]|%[0-9a-f]{2}/iu.test(value);
}

function matchesSegment(rule: string, value: string): boolean {
  if (rule === ':int') return /^\d+$/.test(value);
  if (rule.startsWith(':')) return !value.includes('/');
  return rule === value;
}

// A * corresponds to Flask's <path:...> converter. Only that parameter may
// span multiple components, including a repository name encoded as one argument.
function matchesRoute(rule: string, values: readonly string[]): boolean {
  const parts = rule ? rule.split('/') : [];
  const wildcard = parts.indexOf('*');
  if (wildcard === -1) {
    return parts.length === values.length && parts.every((part, i) => matchesSegment(part, values[i]));
  }
  if (values.length < parts.length) return false;
  const suffix = parts.slice(wildcard + 1);
  return parts.slice(0, wildcard).every((part, i) => matchesSegment(part, values[i])) &&
    suffix.every((part, i) => matchesSegment(part, values[values.length - suffix.length + i]));
}

export function resolveProxyRoute(base: ProxyBase, method: string, values: readonly string[] = []): string | null {
  const methods: Methods = routes[base];
  const rules = methods[(method === 'HEAD' ? 'GET' : method) as keyof Methods];
  const segments = values.flatMap(value => value.split('/'));
  if (!Array.isArray(rules) || !segments.every(isSafePathSegment) || !rules.some(rule => matchesRoute(rule, values))) return null;
  return [base, ...segments.map(encodeURIComponent)].join('/');
}
