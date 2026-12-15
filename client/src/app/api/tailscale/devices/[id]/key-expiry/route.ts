import { isSafePathSegment } from '@/lib/proxy-routes';
import { fetchFromBackend } from '@/lib/backend-url';
import { NextRequest, NextResponse } from 'next/server';
import { getAuthenticatedUser } from '@/lib/auth-helper';

const API_BASE_URL = process.env.BACKEND_URL;

export async function POST(
  request: NextRequest,
  { params }: { params: Promise<{ id: string }> }
) {
  try {
    const authResult = await getAuthenticatedUser();

    if (authResult instanceof NextResponse) {
      return authResult;
    }

    const { headers: authHeaders } = authResult;
    const { id } = await params;
    if (!isSafePathSegment(id)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
    const payload = await request.json();

    const response = await fetchFromBackend(`${API_BASE_URL}/tailscale_api/tailscale/devices/${id}/key-expiry`, {
      method: 'POST',
      headers: {
        ...authHeaders,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
      credentials: 'include',
    });

    if (!response.ok) {
      const text = await response.text();
      return NextResponse.json({ error: text || 'Failed to update key expiry' }, { status: response.status });
    }

    const data = await response.json();
    return NextResponse.json(data);
  } catch (error) {
    console.error('[api/tailscale/devices/[id]/key-expiry] Error:', error);
    return NextResponse.json({ error: 'Failed to update key expiry' }, { status: 500 });
  }
}
