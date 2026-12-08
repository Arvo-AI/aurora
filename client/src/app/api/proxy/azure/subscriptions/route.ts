import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

async function handler(request: NextRequest) {
  return forwardRequest(request, 'GET', '/api/azure-subscriptions', 'azure-subscriptions', { passBody: false });
}

export { handler as GET, handler as POST };
