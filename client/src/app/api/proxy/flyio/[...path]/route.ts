import { NextRequest } from 'next/server';
import { forwardScopedRequest } from '@/lib/backend-proxy';

async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> },
) {
  const { path } = await params;
  return forwardScopedRequest(request, '/flyio_api/flyio', path, 'flyio');
}

export { handler as GET, handler as POST, handler as DELETE };
