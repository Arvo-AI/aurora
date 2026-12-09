import { NextRequest } from 'next/server';
import { forwardScopedRequest } from '@/lib/backend-proxy';

async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> },
) {
  const { path } = await params;
  return forwardScopedRequest(request, '/api/onboarding', path, 'onboarding');
}

export { handler as GET, handler as POST, handler as PUT, handler as DELETE };
