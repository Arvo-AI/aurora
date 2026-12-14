import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

// PUT /api/chat-sessions/[sessionId]/visibility — share a chat with the org
// ({ visibility: "org" }) or make it private again ({ visibility: "private" }).
// The backend decides who may change it (the owner or an admin).
export async function PUT(
  request: NextRequest,
  { params }: { params: Promise<{ sessionId: string }> },
) {
  const { sessionId } = await params;
  if (!isSafePathSegment(sessionId)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  return forwardRequest(request, 'PUT', `/chat_api/sessions/${sessionId}/visibility`, 'chat visibility');
}
