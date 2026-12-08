import { NextResponse } from 'next/server'
import { auth } from '@/auth'
import { fetchFromBackend } from './backend-url'

export interface AuthResult {
  userId: string
  orgId?: string
  role?: string
  headers: Record<string, string>
}

const INTERNAL_API_SECRET = process.env.INTERNAL_API_SECRET || ''

if (!INTERNAL_API_SECRET) {
  console.warn('[auth-helper] INTERNAL_API_SECRET not set — requests to Flask will fail if the server requires it')
}

/**
 * Get authenticated user from Auth.js session
 */
export async function getAuthenticatedUser(): Promise<AuthResult | NextResponse> {  
  const session = await auth()
  
  if (!session?.userId) {
    return NextResponse.json({ error: 'Unauthorized' }, { status: 401 })
  }

  const headers: Record<string, string> = {
    'X-User-ID': session.userId,
  }

  if (session.orgId && session.orgId.trim() !== '') {
    headers['X-Org-ID'] = session.orgId
  }

  if (INTERNAL_API_SECRET) {
    headers['X-Internal-Secret'] = INTERNAL_API_SECRET
  }

  return {
    userId: session.userId,
    orgId: session.orgId,
    role: session.user?.role,
    headers,
  }
}

/**
 * Make authenticated request with Auth.js user ID header
 */
export async function makeAuthenticatedRequest(
  url: string,
  options: RequestInit = {},
  additionalHeaders: Record<string, string> = {}
): Promise<Response> {
  const authResult = await getAuthenticatedUser()

  if (authResult instanceof NextResponse) {
    throw new Error('User not authenticated')
  }

  // Default 30s timeout unless caller provides their own signal
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 30_000)
  if (options.signal) {
    options.signal.addEventListener('abort', () => controller.abort())
  }

  try {
    const headers = new Headers(options.headers)
    for (const [name, value] of Object.entries(additionalHeaders)) headers.set(name, value)
    for (const name of ['X-User-ID', 'X-Org-ID', 'X-Internal-Secret']) headers.delete(name)
    for (const [name, value] of Object.entries(authResult.headers)) headers.set(name, value)
    return await fetchFromBackend(url, {
      ...options,
      signal: controller.signal,
      headers,
    })
  } finally {
    clearTimeout(timeout)
  }
}
