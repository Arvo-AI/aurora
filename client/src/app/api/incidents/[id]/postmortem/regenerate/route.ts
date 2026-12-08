import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

export async function POST(
  request: NextRequest,
  { params }: { params: Promise<{ id: string }> }
) {
  const { id } = await params;
  if (!isSafePathSegment(id)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  return forwardRequest(
    request,
    'POST',
    `/api/incidents/${id}/postmortem/regenerate`,
    'Failed to regenerate postmortem',
  );
}
