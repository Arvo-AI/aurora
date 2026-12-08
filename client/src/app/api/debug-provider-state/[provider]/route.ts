import { isSafePathSegment } from '@/lib/proxy-routes';
import { fetchFromBackend } from '@/lib/backend-url'
import { NextRequest, NextResponse } from 'next/server'
import { getAuthenticatedUser } from '@/lib/auth-helper'

const API_BASE_URL = process.env.BACKEND_URL

export async function GET(
  request: NextRequest,
  { params }: { params: { provider: string } }
) {
  try {
    const authResult = await getAuthenticatedUser()

    if (authResult instanceof NextResponse) {
      return authResult // Return the error response
    }

    const { userId, headers: authHeaders } = authResult

    const { provider } = await params
    if (!isSafePathSegment(provider)) return Response.json({ error: 'Invalid route parameter' }, { status: 400 });

    // Validate provider
    const validProviders = ['gcp', 'aws', 'azure']
    if (!validProviders.includes(provider)) {
      return NextResponse.json(
        { error: `Invalid provider: ${provider}. Must be one of: ${validProviders.join(', ')}` },
        { status: 400 }
      )
    }

    // Prepare backend request headers (no debug password required)
    const backendHeaders = {
      ...authHeaders,
    }

    const response = await fetchFromBackend(`${API_BASE_URL}/debug_api/debug-provider-state/${provider}`, {
      method: 'GET',
      headers: backendHeaders,
    })

    if (!response.ok) {
      const errorText = await response.text()
      console.error('Backend error:', errorText)
      
      // Handle unauthorized errors
      if (response.status === 401) {
        return NextResponse.json(
          { error: 'Unauthorized access to debug data' },
          { status: 401 }
        )
      }
      
      return NextResponse.json(
        { error: `Failed to fetch debug data for ${provider} from backend` },
        { status: response.status }
      )
    }

    const data = await response.json()
    return NextResponse.json(data)

  } catch (err) {
    console.error('Error in debug-provider-state/[provider] route:', err)
    return NextResponse.json(
      { error: 'Internal server error' },
      { status: 500 }
    )
  }
}
