import { NextRequest } from 'next/server';
import { forwardScopedRequest } from '@/lib/backend-proxy';

async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> },
) {
  const { path } = await params;
  // Connecting checks the login against the instance, which can take a while when it is unreachable.
  return forwardScopedRequest(request, '/redis', path, 'redis', { timeoutMs: 45_000 });
}

export const GET = handler;
export const POST = handler;
export const DELETE = handler;
