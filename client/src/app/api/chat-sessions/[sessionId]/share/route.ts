import { NextRequest } from 'next/server';
import { isSafePathSegment } from '@/lib/proxy-routes';
import { forwardRequest } from '@/lib/backend-proxy';

// GET the chat's share link; PUT { shared } turns it on or off (owner only).
async function forward(request: NextRequest, method: string, params: Promise<{ sessionId: string }>) {
  const { sessionId } = await params;
  if (!isSafePathSegment(sessionId)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  return forwardRequest(request, method, `/chat_api/sessions/${sessionId}/share`, 'chat share');
}

type Ctx = { params: Promise<{ sessionId: string }> };
export const GET = (request: NextRequest, { params }: Ctx) => forward(request, 'GET', params);
export const PUT = (request: NextRequest, { params }: Ctx) => forward(request, 'PUT', params);
