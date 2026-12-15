import { fetchFromBackend } from '@/lib/backend-url'
import { NextRequest, NextResponse } from 'next/server'
import { getAuthenticatedUser } from '@/lib/auth-helper'
import { env } from '@/lib/server-env'

export async function POST(request: NextRequest) {
  try {
    const authResult = await getAuthenticatedUser()

    if (authResult instanceof NextResponse) {
      return authResult
    }

    const { headers: authHeaders } = authResult
    const body = await request.json()

    const backendResp = await fetchFromBackend(`${env.BACKEND_URL}/api/vms/check-connection`, {
      method: 'POST',
      headers: {
        ...authHeaders,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(body),
    })

    const data = await backendResp.json()
    
    // Pass through the response as-is (backend returns {success, error, connectedAs})
    // even for 4xx status codes so the frontend gets the actual error message
    return NextResponse.json(data, { status: backendResp.status })
  } catch (error) {
    console.error('Error checking connection:', error)
    return NextResponse.json(
      { error: 'Failed to check connection' },
      { status: 500 }
    )
  }
}
