import { NextRequest } from 'next/server'
import { forwardPublicRequest } from '@/lib/backend-proxy'

// Nobody is signed in here by definition: the claim link in the body is the
// proof. The backend answers with a one-time token, never a session.
export async function POST(request: NextRequest) {
  return forwardPublicRequest(request, 'POST', '/api/laptops/enter', 'laptop-enter')
}
