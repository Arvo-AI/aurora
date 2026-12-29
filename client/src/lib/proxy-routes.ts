// Backend prefixes that have a catch-all browser route. Any sub-path under one is forwarded.
const bases = [
  '/aws', '/users', '/workspaces', '/azure', '/cloudflare_api/cloudflare', '/gitlab', '/bitbucket',
  '/flyio_api/flyio', '/ovh_api/ovh', '/scaleway_api/scaleway', '/oci_api/oci', '/api/memory', '/api/rca-emails',
  '/api/rca-phones', '/api/onboarding', '/api/org/teams', '/api/org/connector-access', '/mcp/servers',
  '/slack/channels', '/teams/channels', '/coroot', '/thousandeyes', '/rabbitmq', '/sqlserver', '/redis', '/spinnaker',
  '/api/kubeconfig',
] as const;

export type ProxyBase = typeof bases[number];

export function isSafePathSegment(value: string): boolean {
  return value !== '' && value !== '.' && value !== '..' &&
    !/[/\\?#%\p{Cc}\p{Cs}]/iu.test(value);
}

// A value may hold several components, such as a repository name passed as one argument.
export function resolveProxyRoute(base: ProxyBase, values: readonly string[] = []): string | null {
  const segments = values.flatMap(value => value.split('/'));
  if (!segments.every(isSafePathSegment)) return null;
  return [base, ...segments.map(encodeURIComponent)].join('/');
}
