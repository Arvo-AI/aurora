import { NextResponse } from 'next/server';
import { SignJWT } from 'jose';
import { auth } from '@/auth';

const encoder = new TextEncoder();

export async function GET() {
  const session = await auth();

  if (!session?.userId || !session.orgId) {
    return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
  }

  const signingKey = process.env.CHAT_WS_SIGNING_KEY;
  if (!signingKey || encoder.encode(signingKey).length < 32 || signingKey === process.env.INTERNAL_API_SECRET) {
    return NextResponse.json({ error: 'Chat authentication is unavailable' }, { status: 503 });
  }

  const token = await new SignJWT({
    userId: session.userId,
    orgId: session.orgId,
    aud: 'chatbot-ws',
    jti: crypto.randomUUID(),
  })
    .setProtectedHeader({ alg: 'HS256' })
    .setIssuedAt()
    .setExpirationTime('120s')
    .sign(encoder.encode(signingKey));

  return NextResponse.json({ token }, { headers: { 'Cache-Control': 'private, no-store' } });
}
