import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest, NextResponse } from 'next/server';
import { proxyModelRouting } from '@/lib/model-routing-proxy';

export async function POST(request: NextRequest, { params }: { params: Promise<{ runId: string }> }) {
  const { runId } = await params;
  if (!isSafePathSegment(runId)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  if (!/^\d{1,18}$/.test(runId)) return NextResponse.json({ error: 'Invalid run id' }, { status: 400 });
  const body = await request.json().catch(() => null);
  const feedback = body?.feedback ?? null;
  if (feedback !== null && feedback !== 'right' && feedback !== 'wrong') {
    return NextResponse.json({ error: 'Invalid feedback' }, { status: 400 });
  }
  return proxyModelRouting(`/runs/${runId}/feedback`, { method: 'POST', body: { feedback } });
}
