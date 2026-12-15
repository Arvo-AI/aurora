import { NextResponse } from 'next/server';
import { getAuthenticatedUser } from '@/lib/auth-helper';
import { isAdmin } from '@/lib/roles';
import { fetchFromBackend } from '@/lib/backend-url';

const API_BASE_URL = process.env.BACKEND_URL;

/** Forward one model-routing call to the backend with the caller's identity. */
export async function proxyModelRouting(
  path: string,
  init: { method: 'GET' | 'PUT' | 'POST'; body?: unknown; adminOnly?: boolean },
): Promise<NextResponse> {
  try {
    if (!API_BASE_URL) return NextResponse.json({ error: 'BACKEND_URL not configured' }, { status: 500 });
    const authResult = await getAuthenticatedUser();
    if (authResult instanceof NextResponse) return authResult;
    const { headers: authHeaders, role } = authResult;
    if (init.adminOnly && !isAdmin(role)) return NextResponse.json({ error: 'Forbidden' }, { status: 403 });

    const response = await fetchFromBackend(`${API_BASE_URL}/api/model-routing${path}`, {
      method: init.method,
      headers: init.body === undefined ? authHeaders : { ...authHeaders, 'Content-Type': 'application/json' },
      body: init.body === undefined ? undefined : JSON.stringify(init.body),
      cache: 'no-store',
    });
    const payload = await response.json().catch(() => ({ error: 'Unexpected response' }));
    return NextResponse.json(payload, { status: response.status });
  } catch (error) {
    console.error(`[api/model-routing${path}] Error:`, error);
    return NextResponse.json({ error: 'Model routing request failed' }, { status: 500 });
  }
}
