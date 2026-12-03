import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

// Admins pass ?scope=org to list every token in the org.
export async function GET(req: NextRequest) {
  const path = req.nextUrl.searchParams.get('scope') === 'org' ? '/api/mcp/tokens/org' : '/api/mcp/tokens';
  return forwardRequest(req, 'GET', path, 'mcp/tokens');
}

export async function POST(req: NextRequest) {
  return forwardRequest(req, 'POST', '/api/mcp/tokens', 'mcp/tokens');
}
