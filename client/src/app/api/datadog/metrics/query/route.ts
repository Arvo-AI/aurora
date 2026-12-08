import { fetchFromBackend } from '@/lib/backend-url';
import { NextRequest, NextResponse } from 'next/server';
import { getAuthenticatedUser } from '@/lib/auth-helper';

const API_BASE_URL = process.env.BACKEND_URL;

export async function POST(request: NextRequest) {
  try {
    const authResult = await getAuthenticatedUser();

    if (authResult instanceof NextResponse) {
      return authResult;
    }

    const { headers: authHeaders } = authResult;
    const payload = await request.json();

    // Forward ?account=<label> so a specific Datadog org can be targeted.
    const account = new URL(request.url).searchParams.get('account');
    const url = account
      ? `${API_BASE_URL}/datadog/metrics/query?account=${encodeURIComponent(account)}`
      : `${API_BASE_URL}/datadog/metrics/query`;

    const response = await fetchFromBackend(url, {
      method: 'POST',
      headers: {
        ...authHeaders,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
      credentials: 'include',
      cache: 'no-store',
    });

    if (!response.ok) {
      const text = await response.text();
      return NextResponse.json({ error: text || 'Failed to query Datadog metrics' }, { status: response.status });
    }

    const data = await response.json();
    return NextResponse.json(data);
  } catch (error) {
    console.error('[api/datadog/metrics/query] Error:', error);
    return NextResponse.json({ error: 'Failed to query Datadog metrics' }, { status: 500 });
  }
}
