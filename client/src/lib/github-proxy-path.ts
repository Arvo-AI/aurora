// Browser operations that may receive the internal GitHub proxy credentials.
// Provider callbacks and webhooks have their own authentication and entry points.
const operations = new Map<string, readonly string[]>([
  ['GET', ['status', 'auth-config', 'user-repos', 'repo-selections', 'app/install',
    'app/installations', 'app/discover-installations']],
  ['POST', ['login', 'disconnect', 'repo-selections', 'repo-metadata/generate',
    'app/claim-pending', 'app/link-pending/start', 'app/link-pending/finish']],
  ['DELETE', ['repo-selections']],
]);

const parameterizedOperations = new Map<string, RegExp>([
  ['GET', /^user-branches\/[a-zA-Z0-9._-]+\/[a-zA-Z0-9._-]+$/],
  ['PUT', /^repo-selections\/[a-zA-Z0-9._-]+\/[a-zA-Z0-9._-]+\/(metadata|change-gating)$/],
  ['POST', /^app\/installations\/[0-9]+\/claim$/],
  ['DELETE', /^app\/installations\/[0-9]+$/],
]);

export function githubProxyPath(method: string, path: string[]): string | undefined {
  // Next.js can supply a repository's owner/name as one decoded parameter.
  const target = path.join('/');
  const segments = target.split('/');
  if (segments.some(s => !s || s === '.' || s === '..' || /[^a-zA-Z0-9._-]/.test(s))) {
    return undefined;
  }

  const operation = method === 'HEAD' ? 'GET' : method;
  if (operations.get(operation)?.includes(target) || parameterizedOperations.get(operation)?.test(target)) {
    return `/github/${target}`;
  }
  return undefined;
}
