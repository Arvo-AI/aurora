import { NextRequest, NextResponse } from 'next/server'
import { forwardRequest } from '@/lib/backend-proxy'

type Context = { params: Promise<{ id: string }> }

const notFound = () => NextResponse.json({ error: 'Laptop not found.' }, { status: 404 })
const isLaptopId = (id: string) => /^[0-9a-f-]{36}$/i.test(id)

// Share a laptop with the organization, or stop. The backend lets only its owner.
export async function PATCH(request: NextRequest, { params }: Context) {
  const { id } = await params
  if (!isLaptopId(id)) return notFound()
  return forwardRequest(request, 'PATCH', `/api/laptops/${id}`, 'laptops')
}

export async function DELETE(request: NextRequest, { params }: Context) {
  const { id } = await params
  if (!isLaptopId(id)) return notFound()
  return forwardRequest(request, 'DELETE', `/api/laptops/${id}`, 'laptops')
}
