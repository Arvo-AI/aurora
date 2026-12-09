import { NextRequest } from 'next/server';
import { forwardScopedRequest } from '@/lib/backend-proxy';

// Proxies /api/slack/channels/** to the Flask backend /slack/channels/**.
// Kept separate from /api/slack (base connect/status/disconnect) so the
// channel-management endpoints (list/refresh/dismiss/restore/metadata/card-channel)
// are reachable through the required backend proxy boundary.
async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path?: string[] }> },
) {
  const { path } = await params;
  return forwardScopedRequest(request, '/slack/channels', path, 'slack');
}

export { handler as GET, handler as POST, handler as PUT, handler as DELETE };
