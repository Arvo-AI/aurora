import { fetchFromBackend } from '@/lib/backend-url';
import { NextRequest, NextResponse } from 'next/server';
import { getAuthenticatedUser } from '@/lib/auth-helper';
import { isAdmin } from '@/lib/roles';

const API_BASE_URL = process.env.BACKEND_URL;

export async function GET(request: NextRequest) {
  try {
    if (!API_BASE_URL) return NextResponse.json({ error: 'BACKEND_URL not configured' }, { status: 500 });
    const authResult = await getAuthenticatedUser();
    if (authResult instanceof NextResponse) return authResult;
    const { headers: authHeaders, role } = authResult;
    if (!isAdmin(role)) return NextResponse.json({ error: 'Forbidden' }, { status: 403 });
    const params = request.nextUrl.searchParams.toString();
    const url = `${API_BASE_URL}/api/llm-usage/cost-over-time${params ? `?${params}` : ''}`;
    const response = await fetchFromBackend(url, { method: 'GET', headers: authHeaders, credentials: 'include', cache: 'no-store' });
    if (!response.ok) {
      const text = await response.text();
      return NextResponse.json({ error: text || 'Failed to fetch cost data' }, { status: response.status });
    }
    return NextResponse.json(await response.json());
  } catch (error) {
    console.error('[api/llm-usage/cost-over-time] Error:', error);
    return NextResponse.json({ error: 'Failed to load cost data' }, { status: 500 });
  }
}
