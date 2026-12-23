import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest, NextResponse } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

type Params = { params: Promise<{ tokenId: string }> };

// The backend path for this token, or an error response. Admins pass
// ?scope=org to act on another member's token.
async function backendPath(req: NextRequest, { params }: Params, org = req.nextUrl.searchParams.get('scope') === 'org') {
  const { tokenId } = await params;
  if (!isSafePathSegment(tokenId)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  if (!/^\d+$/.test(tokenId)) {
    return NextResponse.json({ error: 'Token not found or unauthorized' }, { status: 404 });
  }
  return `${org ? '/api/mcp/tokens/org' : '/api/mcp/tokens'}/${tokenId}`;
}

export async function DELETE(req: NextRequest, ctx: Params) {
  const path = await backendPath(req, ctx);
  return typeof path === 'string' ? forwardRequest(req, 'DELETE', path, 'mcp/tokens') : path;
}

// Rotate: a new secret for the same token.
export async function POST(req: NextRequest, ctx: Params) {
  const path = await backendPath(req, ctx);
  return typeof path === 'string' ? forwardRequest(req, 'POST', `${path}/rotate`, 'mcp/tokens') : path;
}

// Admins change when a token expires.
export async function PATCH(req: NextRequest, ctx: Params) {
  const path = await backendPath(req, ctx, true);
  return typeof path === 'string' ? forwardRequest(req, 'PATCH', path, 'mcp/tokens') : path;
}
