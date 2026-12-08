import { NextRequest, NextResponse } from 'next/server';
import { getAuthenticatedUser } from '@/lib/auth-helper';
import { buildBackendUrl, fetchBackend } from '@/lib/backend-url';
import { ProxyBase, resolveProxyRoute } from '@/lib/proxy-routes';

const FETCH_TIMEOUT_MS = 15000;

type RouteContext = { params: Promise<{ path: string[] }> };

function backendError(text: string): string {
  try {
    const parsed = JSON.parse(text);
    if (parsed?.error) return String(parsed.error);
  } catch {
    // Not JSON: fall through to the raw text.
  }
  return text.trim() || 'Backend request failed';
}

/**
 * Catch-all handler for a connector whose browser routes map one to one onto
 * backend routes. Only the operations listed for `base` in proxy-routes are forwarded.
 */
export function connectorProxy(base: ProxyBase, label: string) {
  return async function proxyToBackend(request: NextRequest, { params }: RouteContext) {
    const apiBaseUrl = process.env.BACKEND_URL;
    if (!apiBaseUrl) {
      return NextResponse.json({ error: 'BACKEND_URL is not configured' }, { status: 500 });
    }
    try {
      const authResult = await getAuthenticatedUser();
      if (authResult instanceof NextResponse) return authResult;

      const { path } = await params;
      const backendPath = resolveProxyRoute(base, request.method, path);
      if (!backendPath) return NextResponse.json({ error: 'Not found' }, { status: 404 });
      const backendUrl = buildBackendUrl(apiBaseUrl, backendPath, request.nextUrl.searchParams);
      if (!backendUrl) return NextResponse.json({ error: 'Invalid backend path' }, { status: 400 });

      const controller = new AbortController();
      const timeoutId = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
      const fetchOptions: RequestInit = {
        method: request.method,
        headers: { ...authResult.headers, 'Content-Type': 'application/json' },
        signal: controller.signal,
      };
      if (request.method !== 'GET' && request.method !== 'HEAD') {
        const body = await request.text();
        if (body) fetchOptions.body = body;
      }

      let response: Response;
      try {
        response = await fetchBackend(backendUrl, fetchOptions);
      } finally {
        clearTimeout(timeoutId);
      }

      if (request.method === 'HEAD' || response.status === 204) {
        return new NextResponse(null, { status: response.status });
      }
      const text = await response.text();
      if (!response.ok) {
        console.error(`[${label}] Backend request failed:`, response.status);
        return NextResponse.json({ error: backendError(text) }, { status: response.status });
      }
      if (!text) return NextResponse.json(null, { status: response.status });
      try {
        return NextResponse.json(JSON.parse(text));
      } catch {
        return NextResponse.json({ error: 'Non-JSON response from backend' }, { status: 502 });
      }
    } catch (error) {
      if (error instanceof Error && error.name === 'AbortError') {
        return NextResponse.json({ error: 'Connection timeout' }, { status: 504 });
      }
      console.error(`[${label}] Error:`, error instanceof Error ? error.message : 'Unknown error');
      return NextResponse.json({ error: 'Internal server error' }, { status: 500 });
    }
  };
}
