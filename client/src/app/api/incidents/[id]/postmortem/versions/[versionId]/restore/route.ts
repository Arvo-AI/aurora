import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

export async function POST(
  request: NextRequest,
  { params }: { params: Promise<{ id: string; versionId: string }> }
) {
  const { id, versionId } = await params;
  if (![id, versionId].every(isSafePathSegment)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  return forwardRequest(
    request,
    'POST',
    `/api/incidents/${id}/postmortem/versions/${versionId}/restore`,
    'Failed to restore postmortem version',
  );
}
