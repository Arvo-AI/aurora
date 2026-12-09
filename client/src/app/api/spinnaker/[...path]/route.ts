import { NextRequest, NextResponse } from 'next/server';
import { getAuthenticatedUser } from '@/lib/auth-helper';
import { buildBackendUrl, fetchBackend } from '@/lib/backend-url';
import { resolveProxyRoute } from '@/lib/proxy-routes';

const API_BASE_URL = process.env.BACKEND_URL;
const FETCH_TIMEOUT_MS = 15000;

async function proxyToBackend(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) {
  if (!API_BASE_URL) {
    return NextResponse.json({ error: 'BACKEND_URL is not configured' }, { status: 500 });
  }

  try {
    const authResult = await getAuthenticatedUser();
    if (authResult instanceof NextResponse) {
      return authResult;
    }

    const { path } = await params;
    const backendPath = resolveProxyRoute('/spinnaker', request.method, path);
    if (!backendPath) return NextResponse.json({ error: 'Not found' }, { status: 404 });
    const backendUrl = buildBackendUrl(API_BASE_URL, backendPath, request.nextUrl.searchParams);
    if (!backendUrl) return NextResponse.json({ error: 'Invalid backend path' }, { status: 400 });
    const { headers: authHeaders } = authResult;

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);

    const fetchOptions: RequestInit = {
      method: request.method,
      headers: { ...authHeaders, 'Content-Type': 'application/json' },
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

    if (!response.ok) {
      const text = await response.text();
      console.error('[api/spinnaker] Backend request failed:', response.status);
      let errorMessage: string;
      try {
        const parsed = JSON.parse(text);
        errorMessage = parsed?.error ? String(parsed.error) : text.trim() || 'Backend request failed';
      } catch {
        errorMessage = text.trim() || 'Backend request failed';
      }
      return NextResponse.json(
        { error: errorMessage },
        { status: response.status },
      );
    }

    if (response.headers.get('content-length') === '0') {
      return NextResponse.json(null, { status: response.status });
    }

    const text = await response.text();
    if (!text) {
      return NextResponse.json(null, { status: response.status });
    }
    try {
      const data = JSON.parse(text);
      return NextResponse.json(data);
    } catch {
      return NextResponse.json(
        { error: 'Non-JSON response from backend' },
        { status: 502 },
      );
    }
  } catch (error) {
    if (error instanceof Error && error.name === 'AbortError') {
      return NextResponse.json({ error: 'Connection timeout' }, { status: 504 });
    }
    console.error('[api/spinnaker] Error:', error instanceof Error ? error.message : 'Unknown error');
    return NextResponse.json({ error: 'Internal server error' }, { status: 500 });
  }
}

export const GET = proxyToBackend;
export const POST = proxyToBackend;
export const PUT = proxyToBackend;
export const DELETE = proxyToBackend;
