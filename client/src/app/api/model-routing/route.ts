import { NextRequest } from 'next/server';
import { proxyModelRouting } from '@/lib/model-routing-proxy';

export async function GET(request: NextRequest) {
  const days = request.nextUrl.searchParams.get('days');
  const query = days && /^\d{1,3}$/.test(days) ? `?days=${days}` : '';
  return proxyModelRouting(query, { method: 'GET' });
}
