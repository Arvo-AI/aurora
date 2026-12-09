import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest } from 'next/server';
import { forwardAuthenticatedGet } from '@/lib/backend-proxy';

export async function GET(
  request: NextRequest,
  { params }: { params: Promise<{ projectKey: string }> },
) {
  const { projectKey } = await params;
  if (!isSafePathSegment(projectKey)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  return forwardAuthenticatedGet(
    request,
    `/jira/projects/${encodeURIComponent(projectKey)}/field-options`,
    'list Jira field options',
  );
}
