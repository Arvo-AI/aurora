import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest, NextResponse } from 'next/server';
import { proxyModelRouting } from '@/lib/model-routing-proxy';

export async function GET(_request: NextRequest, { params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  if (!isSafePathSegment(id)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  if (!/^[0-9a-fA-F-]{36}$/.test(id)) return NextResponse.json({ error: 'Invalid incident id' }, { status: 400 });
  return proxyModelRouting(`/incidents/${id}`, { method: 'GET' });
}
