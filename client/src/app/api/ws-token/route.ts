import { NextResponse } from 'next/server';
import { SignJWT } from 'jose';
import { auth } from '@/auth';

const encoder = new TextEncoder();

export async function GET() {
  const session = await auth();

  if (!session?.userId || !session.orgId) {
    return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
  }

  // CHAT_WS_SIGNING_KEY when it is set. An install that has not set one keeps the key it had
  // before the setting existed, derived from INTERNAL_API_SECRET. server/utils/auth/chat_token.py
  // applies the same rule on the chatbot.
  const configured = process.env.CHAT_WS_SIGNING_KEY || '';
  const internal = process.env.INTERNAL_API_SECRET || '';
  let signingKey = '';
  if (configured.trim()) {
    if (encoder.encode(configured).length >= 32 && configured !== internal) signingKey = configured;
  } else if (internal.trim()) {
    signingKey = internal + 'aurora:ws-token-signing';
  }
  if (!signingKey) {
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
