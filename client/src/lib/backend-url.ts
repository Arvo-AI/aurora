import { isSafePathSegment } from './proxy-routes';
import { hasUnsafePathname } from './backend-path';
import { env, internalSecretOptional, validInternalSecret } from './server-env';

/** The origin comes only from deployment configuration. Query values are never parsed as path components. */
export function buildBackendUrl(base: string, path: string, query: URLSearchParams): URL | null {
  if (!path.startsWith('/') || path.startsWith('//') || hasUnsafePathname(path)) return null;
  const parts = path.slice(1).split('/');
  if (parts.at(-1) === '') parts.pop();
  let encoded: string[];
  try {
    const decoded = parts.map(decodeURIComponent);
    if (!decoded.every(isSafePathSegment)) return null;
    encoded = decoded.map(encodeURIComponent);
  } catch {
    return null;
  }
  const url = new URL(base);
  if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error('Invalid BACKEND_URL');
  }
  const prefix = url.pathname.replace(/\/$/, '') + '/';
  const trailing = encoded.length && path.endsWith('/') ? '/' : '';
  const expected = prefix + encoded.join('/') + trailing;
  url.pathname = expected;
  if (url.pathname !== expected || !url.pathname.startsWith(prefix)) return null;
  url.search = query.toString();
  return url;
}

const REDIRECTS = new Set([301, 302, 303, 307, 308]);

/** Check the supplied path before a URL parser can normalize it. */
export function configuredBackendTarget(base: string, input: string): URL | null {
  const parts = /^(https?:\/\/[^/?#\\\s]+)(\/[^?#]*)?(\?[^#]*)?$/i.exec(input);
  if (!parts || !URL.canParse(parts[1])) return null;
  const configured = new URL(base);
  const source = new URL(parts[1]);
  if (source.username || source.password || source.origin !== configured.origin) return null;
  const prefix = configured.pathname.replace(/\/$/, '');
  let rawPath = parts[2] || '/';
  // A BACKEND_URL written with a trailing slash makes `${BACKEND_URL}/path` double the slash at the join.
  // Only that one position is forgiven; a doubled slash anywhere else is still refused below.
  if (base.endsWith('/') && rawPath.startsWith(prefix + '//')) rawPath = prefix + rawPath.slice(prefix.length + 1);
  if (rawPath !== prefix && !rawPath.startsWith(prefix + '/')) return null;
  const target = buildBackendUrl(base, rawPath.slice(prefix.length) || '/', new URLSearchParams());
  if (target) target.search = parts[3] || '';
  return target;
}

/** For first-party API handlers that already assemble a complete backend URL. */
export async function fetchFromBackend(input: string, init: RequestInit = {}): Promise<Response> {
  if (!validInternalSecret(process.env.INTERNAL_API_SECRET) && !internalSecretOptional()) {
    return Response.json({ error: "Backend authentication is unavailable" }, { status: 503 });
  }
  const target = configuredBackendTarget(env.BACKEND_URL, input);
  if (!target) return Response.json({ error: 'Invalid backend target' }, { status: 400 });
  return fetchBackend(target, init);
}

/** Werkzeug can canonicalize a trailing slash. No other redirect may receive the service headers. */
export async function fetchBackend(url: URL, options: RequestInit, send: typeof fetch = fetch): Promise<Response> {
  const init = { ...options, redirect: 'manual' as const };
  const first = await send(url, init);
  if (!REDIRECTS.has(first.status)) return first;
  await first.body?.cancel();

  const canonical = new URL(url);
  canonical.pathname = url.pathname.endsWith('/') ? url.pathname.slice(0, -1) : url.pathname + '/';
  const location = first.headers.get('location');
  const method = (init.method || 'GET').toUpperCase();
  const replayable = method === 'GET' || method === 'HEAD' ||
    ((first.status === 307 || first.status === 308) && !(init.body instanceof ReadableStream));
  if (location && replayable && URL.canParse(location, url) && new URL(location, url).href === canonical.href) {
    const second = await send(canonical, init);
    if (!REDIRECTS.has(second.status)) return second;
    await second.body?.cancel();
  }
  return Response.json({ error: 'Unexpected redirect from backend' }, { status: 502 });
}
