import { NextRequest } from 'next/server';
import { auth } from '@/auth';
import { isSafePathSegment } from '@/lib/proxy-routes';
import { forwardPublicRequest, forwardRequest } from '@/lib/backend-proxy';

// A chat shared by link. Signed in, the backend checks the reader's org;
// signed out, it opens only if the chat's org allows public links.
export async function GET(request: NextRequest, { params }: { params: Promise<{ orgId: string; token: string }> }) {
  const { orgId, token } = await params;
  if (!isSafePathSegment(orgId) || !isSafePathSegment(token)) return Response.json({ error: 'Not found' }, { status: 404 });
  const path = `/chat_api/shared/${orgId}/${token}`;
  const session = await auth();
  return session?.userId
    ? forwardRequest(request, 'GET', path, 'shared chat')
    : forwardPublicRequest(request, 'GET', path, 'shared chat');
}
