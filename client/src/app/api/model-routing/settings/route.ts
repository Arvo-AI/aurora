import { NextRequest, NextResponse } from 'next/server';
import { proxyModelRouting } from '@/lib/model-routing-proxy';

export async function PUT(request: NextRequest) {
  const body = await request.json().catch(() => null);
  if (!body || typeof body !== 'object') return NextResponse.json({ error: 'Invalid body' }, { status: 400 });
  return proxyModelRouting('/settings', { method: 'PUT', body, adminOnly: true });
}
