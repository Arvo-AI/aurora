import { NextRequest } from 'next/server';
import { forwardScopedRequest } from '@/lib/backend-proxy';

async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> },
) {
  const { path } = await params;
  // Connecting and saving a query each check against SQL Server, which can take a while.
  return forwardScopedRequest(request, '/sqlserver', path, 'sqlserver', { timeoutMs: 45_000 });
}

export const GET = handler;
export const POST = handler;
export const DELETE = handler;
