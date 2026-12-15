'use client';

import { useCallback, useEffect, useState } from 'react';
import { useParams } from 'next/navigation';
import type { Message } from '@/app/chat/types';
import { MessageItem } from '@/components/chat/message-item';

interface SharedChat { title: string | null; messages: Message[]; truncated?: boolean }
/** Why a valid link didn't open: signed out, or signed in to another org. */
interface Blocked { code: 'sign_in' | 'other_org' }

/** A chat shared by link: a read-only, redacted transcript. No socket, so nothing can be sent. */
export default function SharedChatPage() {
  const { orgId, token } = useParams<{ orgId: string; token: string }>();
  const [chat, setChat] = useState<SharedChat | null>(null);
  const [failed, setFailed] = useState(false);
  const [blocked, setBlocked] = useState<Blocked | null>(null);

  useEffect(() => {
    fetch(`/api/shared-chats/${encodeURIComponent(orgId)}/${encodeURIComponent(token)}`, { cache: 'no-store' })
      .then(async res => {
        if (res.status === 401 || res.status === 403) {
          const data = await res.json().catch(() => ({}));
          if (data?.code === 'sign_in' || data?.code === 'other_org') return setBlocked(data);
        }
        if (!res.ok) throw new Error();
        setChat(await res.json());
      })
      .catch(() => setFailed(true));
  }, [orgId, token]);

  // Only expands tool calls locally.
  const updateMessage = useCallback((id: number, updater: (m: Message) => Message) => {
    setChat(c => c && { ...c, messages: c.messages.map(m => (m.id === id ? updater(m) : m)) });
  }, []);

  if (blocked) {
    const signIn = `/sign-in?callbackUrl=${encodeURIComponent(`/share/${orgId}/${token}`)}`;
    return (
      <main className="mx-auto max-w-md px-6 py-24 text-center">
        <h1 className="text-lg font-medium">
          {blocked.code === 'other_org' ? 'This chat belongs to another organization' : 'Sign in to read this chat'}
        </h1>
        <p className="mt-2 text-sm text-muted-foreground">
          {blocked.code === 'other_org'
            ? "Your account isn't in it. "
            : "It's shared with members of its organization. "}
          No account there? Ask the person who sent you the link to invite you.
        </p>
        {blocked.code === 'sign_in' && (
          <a href={signIn} className="mt-6 inline-block rounded-md border px-4 py-2 text-sm hover:bg-muted">Sign in</a>
        )}
      </main>
    );
  }
  if (failed) {
    return (
      <main className="mx-auto max-w-3xl px-6 py-24 text-center">
        <h1 className="text-lg font-medium">This link doesn&apos;t work</h1>
        <p className="mt-2 text-sm text-muted-foreground">It may have been turned off, or the chat was deleted.</p>
      </main>
    );
  }
  if (!chat) return <main className="mx-auto max-w-3xl px-6 py-24"><div className="h-64 animate-pulse rounded-xl bg-muted/40" /></main>;

  return (
    <main className="mx-auto max-w-3xl px-6 py-10">
      <h1 className="text-xl font-semibold">{chat.title || 'Shared chat'}</h1>
      <p className="mt-1 mb-6 text-xs text-muted-foreground">
        Shared from Aurora. Read-only; recognised secrets are redacted.
        {chat.truncated && ' This chat is long, so only its first part is shown.'}
      </p>
      <div className="space-y-1">
        {chat.messages.map((m, i) => (
          <MessageItem key={m.id} message={m} onUpdateMessage={updateMessage} allMessages={chat.messages} messageIndex={i} />
        ))}
      </div>
    </main>
  );
}
