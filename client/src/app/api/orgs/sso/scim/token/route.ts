import { NextRequest, NextResponse } from 'next/server'
import { forwardRequest } from '@/lib/backend-proxy'

export async function POST(request: NextRequest): Promise<NextResponse> {
  return forwardRequest(request, 'POST', '/api/orgs/sso/scim/token', 'sso-scim-token')
}

export async function DELETE(request: NextRequest): Promise<NextResponse> {
  return forwardRequest(request, 'DELETE', '/api/orgs/sso/scim/token', 'sso-scim-token')
}
