import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

// Admins only (the backend checks): what each MCP token did over a period.
export async function GET(req: NextRequest) {
  return forwardRequest(req, 'GET', '/api/mcp/tokens/activity', 'mcp/tokens/activity');
}
