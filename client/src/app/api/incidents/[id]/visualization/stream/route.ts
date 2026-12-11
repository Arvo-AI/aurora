import { isSafePathSegment } from '@/lib/proxy-routes';
import { fetchFromBackend } from '@/lib/backend-url';
import { NextRequest, NextResponse } from 'next/server';
import { getAuthenticatedUser } from '@/lib/auth-helper';
import { relayServerSentEvents } from '@/lib/sse-relay';

const API_BASE_URL = process.env.BACKEND_URL;

export async function GET(
  request: NextRequest,
  { params }: { params: { id: string } }
) {
  try {
    if (!API_BASE_URL) return new Response('BACKEND_URL not configured', { status: 500 });

    const authResult = await getAuthenticatedUser();
    if (authResult instanceof NextResponse) return authResult;

    const { id } = await params;
    if (!isSafePathSegment(id)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });

    const response = await fetchFromBackend(`${API_BASE_URL}/api/incidents/${id}/visualization/stream`, {
      method: 'GET',
      headers: authResult.headers,
      credentials: 'include',
      signal: request.signal,
    });

    if (!response.ok) return new Response('Failed to connect to visualization stream', { status: response.status });

    const backendBody = response.body;
    if (!backendBody) return new Response('No stream body', { status: 502 });

    return relayServerSentEvents(backendBody, request.signal);
  } catch (error) {
    console.error('[api/incidents/[id]/visualization/stream] Error:', error);
    return new Response('Failed to connect to visualization stream', { status: 500 });
  }
}
