import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

export async function POST(request: NextRequest) {
  return forwardRequest(request, 'POST', '/railway/access-token', 'railway/access-token');
}

export async function DELETE(request: NextRequest) {
  return forwardRequest(request, 'DELETE', '/railway/access-token', 'railway/access-token');
}
