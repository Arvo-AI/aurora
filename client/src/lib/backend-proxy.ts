import { NextRequest, NextResponse } from 'next/server';
import { getAuthenticatedUser } from '@/lib/auth-helper';
import { env } from '@/lib/server-env';
import { buildBackendUrl, fetchBackend } from './backend-url';
import { resolveProxyRoute, type ProxyBase } from './proxy-routes';

const METHODS_WITHOUT_BODY = new Set(['GET', 'HEAD', 'OPTIONS']);

// Extract and forward the request body; multipart is streamed, everything else buffered as text.
async function prepareBody(
  request: NextRequest,
  headers: Record<string, string>,
): Promise<{ body: BodyInit | undefined; useDuplex: boolean }> {
  const ct = request.headers.get('content-type') || '';

  if (ct.includes('multipart/form-data')) {
    headers['Content-Type'] = ct;
    return { body: request.body as unknown as BodyInit, useDuplex: true };
  }

  if (ct.includes('application/json')) {
    headers['Content-Type'] = 'application/json';
    return { body: await request.text(), useDuplex: false };
  }

  if (ct.includes('application/x-www-form-urlencoded')) {
    headers['Content-Type'] = ct;
    return { body: await request.text(), useDuplex: false };
  }

  try {
    const text = await request.text();
    if (text.length > 0) {
      if (ct) headers['Content-Type'] = ct;
      return { body: text, useDuplex: false };
    }
  } catch {
    // no body
  }

  return { body: undefined, useDuplex: false };
}

// Turn a successful backend response into a NextResponse.
function formatSuccessResponse(response: Response, errorLabel: string): Promise<NextResponse> | NextResponse {
  // 204/304 have no body — reading it would throw
  if (response.status === 204 || response.status === 304) {
    return new NextResponse(null, { status: response.status });
  }

  const ct = response.headers.get('content-type') || '';

  if (ct.includes('application/json')) {
    return response.json().then((data) => NextResponse.json(data, { status: response.status }));
  }

  // Redact HTML (e.g. werkzeug debug pages) to prevent info leakage
  if (ct.includes('text/html')) {
    return NextResponse.json(
      { error: `Unexpected HTML response from ${errorLabel}` },
      { status: 502 },
    );
  }

  // Fall back to plain text
  return response.text().then((text) =>
    new NextResponse(text, {
      status: response.status,
      headers: { 'Content-Type': ct || 'text/plain' },
    }),
  );
}

async function errorResponseFromBackend(response: Response, errorLabel: string): Promise<NextResponse> {
  const text = await response.text();
  const ct = response.headers.get('content-type') || '';
  if (ct.includes('text/html')) {
    return NextResponse.json(
      { error: `Unexpected HTML response from ${errorLabel}` },
      { status: 502 },
    );
  }
  if (ct.includes('application/json')) {
    try {
      return NextResponse.json(JSON.parse(text), { status: response.status });
    } catch { /* fall through */ }
  }
  return NextResponse.json(
    { error: text || `Failed to fetch ${errorLabel}` },
    { status: response.status },
  );
}

// Shared core for both the authenticated and public proxies. `baseHeaders` is the
// only thing that differs between them.
async function proxyToBackend(
  request: NextRequest,
  method: string,
  backendPath: string,
  errorLabel: string,
  baseHeaders: Record<string, string>,
  options: { timeoutMs?: number; passBody?: boolean } = {},
): Promise<NextResponse> {
  const { timeoutMs = 30_000, passBody = !METHODS_WITHOUT_BODY.has(method.toUpperCase()) } = options;

  try {
    const { searchParams } = new URL(request.url);
    const url = buildBackendUrl(env.BACKEND_URL, backendPath, searchParams);
    if (!url) return NextResponse.json({ error: 'Invalid backend path' }, { status: 400 });

    const headers: Record<string, string> = { ...baseHeaders };
    if (env.INTERNAL_API_SECRET) {
      headers['X-Internal-Secret'] = env.INTERNAL_API_SECRET;
    }

    let body: BodyInit | undefined;
    let useDuplex = false;
    if (passBody) {
      ({ body, useDuplex } = await prepareBody(request, headers));
    }

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);

    let response: Response;
    try {
      response = await fetchBackend(url, {
        method,
        headers,
        body,
        credentials: 'include',
        cache: 'no-store',
        signal: controller.signal,
        ...(useDuplex ? { duplex: 'half' as const } : {}),
      } as RequestInit);
      clearTimeout(timeoutId);
    } catch (fetchErr: unknown) {
      clearTimeout(timeoutId);
      if (fetchErr instanceof Error && fetchErr.name === 'AbortError') {
        return NextResponse.json({ error: `Request timeout for ${errorLabel}` }, { status: 504 });
      }
      throw fetchErr;
    }

    if (method === 'HEAD') return new NextResponse(null, { status: response.status });
    if (!response.ok) {
      return await errorResponseFromBackend(response, errorLabel);
    }

    return await formatSuccessResponse(response, errorLabel);
  } catch (error) {
    const safeError = error instanceof Error ? { message: error.message, name: error.name } : {};
    console.error(`[api/${errorLabel}] Error:`, safeError);
    return NextResponse.json({ error: `Failed to load ${errorLabel}` }, { status: 500 });
  }
}

// Proxy a Next.js API-route request to the Python backend with auth, timeout, and error normalisation.
export async function forwardRequest(
  request: NextRequest,
  method: string,
  backendPath: string,
  errorLabel: string,
  options: { timeoutMs?: number; passBody?: boolean } = {},
): Promise<NextResponse> {
  const authResult = await getAuthenticatedUser();
  if (authResult instanceof NextResponse) return authResult;

  return proxyToBackend(request, method, backendPath, errorLabel, authResult.headers, options);
}

export async function forwardScopedRequest(
  request: NextRequest,
  base: ProxyBase,
  segments: readonly string[] | undefined,
  errorLabel: string,
  options: { timeoutMs?: number; passBody?: boolean } = {},
): Promise<NextResponse> {
  const path = resolveProxyRoute(base, request.method, segments);
  if (!path) return NextResponse.json({ error: 'Not found' }, { status: 404 });
  return forwardRequest(request, request.method, path, errorLabel, options);
}

/**
 * Proxy a request to the backend *without* a user session.
 *
 * For the handful of endpoints that cannot have one — registration, and the
 * password-reset pair, where the caller is locked out of their account by
 * definition. Still sends the internal API secret, so the backend can tell a
 * request that came through this proxy from one that didn't; the endpoint itself
 * is responsible for its own rate limiting and abuse controls.
 *
 * Use `forwardRequest` for everything else: omitting identity is only correct
 * when the route genuinely has no user to act on behalf of.
 */
export async function forwardPublicRequest(
  request: NextRequest,
  method: string,
  backendPath: string,
  errorLabel: string,
  options: { timeoutMs?: number; passBody?: boolean } = {},
): Promise<NextResponse> {
  return proxyToBackend(request, method, backendPath, errorLabel, {}, options);
}

/**
 * Forward an authenticated GET request to a backend API path,
 * passing through query-string parameters and auth headers.
 */
export async function forwardAuthenticatedGet(
  request: NextRequest,
  backendPath: string,
  errorLabel: string,
): Promise<NextResponse> {
  return forwardRequest(request, 'GET', backendPath, errorLabel);
}
