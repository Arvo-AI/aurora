import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

// Members' Entra account links for per-user MCP servers: GET lists them,
// DELETE /<member>/<label> revokes one. The backend requires connectors:write.
async function proxy(
  request: NextRequest,
  { params }: { params: Promise<{ path?: string[] }> },
) {
  const { path = [] } = await params;
  const suffix = path.map(encodeURIComponent).join('/');
  return forwardRequest(request, request.method, `/mcp/links${suffix ? `/${suffix}` : ''}`, 'mcp links');
}

export const GET = proxy;
export const DELETE = proxy;
