import { NextRequest } from 'next/server';
import { forwardScopedRequest } from '@/lib/backend-proxy';

async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> },
) {
  const { path } = await params;
  return forwardScopedRequest(request, '/scaleway_api/scaleway', path, 'scaleway');
}

export { handler as GET, handler as POST, handler as PUT, handler as DELETE };
