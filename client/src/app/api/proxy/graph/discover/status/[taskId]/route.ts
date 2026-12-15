import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ taskId: string }> },
) {
  const { taskId } = await params;
  if (!isSafePathSegment(taskId)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  const backendPath = `/api/graph/discover/status/${encodeURIComponent(taskId)}`;
  return forwardRequest(request, request.method, backendPath, 'graph-discover-status');
}

export { handler as GET };
