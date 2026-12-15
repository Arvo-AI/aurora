import { isSafePathSegment } from '@/lib/proxy-routes';
import { fetchFromBackend } from '@/lib/backend-url'
import { NextResponse } from 'next/server'
import { getAuthenticatedUser } from '@/lib/auth-helper'

const API_BASE_URL = process.env.BACKEND_URL || 'http://localhost:5080'

export async function DELETE(
  _request: Request,
  { params }: { params: Promise<{ userId: string }> },
) {
  const authResult = await getAuthenticatedUser()
  if (authResult instanceof NextResponse) return authResult

  const { userId } = await params
  if (!isSafePathSegment(userId)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });
  const response = await fetchFromBackend(`${API_BASE_URL}/api/orgs/members/${userId}`, {
    method: 'DELETE',
    headers: authResult.headers,
  })

  const data = await response.json()
  return NextResponse.json(data, { status: response.status })
}
