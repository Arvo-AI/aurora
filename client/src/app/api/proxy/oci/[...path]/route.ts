import { NextRequest } from 'next/server';
import { forwardScopedRequest } from '@/lib/backend-proxy';

async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> },
) {
  const { path } = await params;
  return forwardScopedRequest(request, '/oci_api/oci', path, 'oci');
}

export { handler as GET, handler as POST };
