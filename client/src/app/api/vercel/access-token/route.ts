import { NextRequest } from 'next/server';
import { forwardRequest } from '@/lib/backend-proxy';

export async function POST(request: NextRequest) {
  return forwardRequest(request, 'POST', '/vercel/access-token', 'vercel/access-token');
}

export async function DELETE(request: NextRequest) {
  return forwardRequest(request, 'DELETE', '/vercel/access-token', 'vercel/access-token');
}
