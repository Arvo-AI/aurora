import { isSafePathSegment } from '@/lib/proxy-routes';
import { NextRequest, NextResponse } from 'next/server'
import { forwardRequest } from '@/lib/backend-proxy'

type Params = { params: Promise<{ domainId: string }> }

export async function POST(request: NextRequest, { params }: Params): Promise<NextResponse> {
  const { domainId } = await params
  if (!isSafePathSegment(domainId)) return NextResponse.json({ error: 'Invalid route parameter' }, { status: 400 });
  return forwardRequest(request, 'POST', `/api/orgs/sso/domains/${encodeURIComponent(domainId)}/verify`, 'sso-domains')
}
