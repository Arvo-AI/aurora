import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

export async function PUT(request: NextRequest) {
  return forwardRequest(request, 'PUT', '/pagerduty/webhook-secret', 'pagerduty/webhook-secret');
}
