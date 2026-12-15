import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest, NextResponse } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

// Admins pass ?scope=org to revoke another member's token.
export async function DELETE(req: NextRequest, { params }: { params: Promise<{ tokenId: string }> }) {
  const { tokenId } = await params;
  if (!isSafePathSegment(tokenId)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  if (!/^\d+$/.test(tokenId)) {
    return NextResponse.json({ error: 'Token not found or unauthorized' }, { status: 404 });
  }
  const base = req.nextUrl.searchParams.get('scope') === 'org' ? '/api/mcp/tokens/org' : '/api/mcp/tokens';
  return forwardRequest(req, 'DELETE', `${base}/${tokenId}`, 'mcp/tokens');
}
