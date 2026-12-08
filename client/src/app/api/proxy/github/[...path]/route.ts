import { NextRequest, NextResponse } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';
import { githubProxyPath } from '@/lib/github-proxy-path';

async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> },
) {
  const { path } = await params;
  const backendPath = githubProxyPath(request.method, path);
  if (!backendPath) {
    return NextResponse.json({ error: 'Not found' }, { status: 404 });
  }
  return forwardRequest(request, request.method, backendPath, 'github', { redirect: 'error' });
}

export { handler as GET, handler as POST, handler as PUT, handler as DELETE };
