'use client';

import { use, useCallback, useEffect, useState } from 'react';
import type { Message } from '@/app/chat/types';
import { MessageItem } from '@/components/chat/message-item';

interface SharedChat { title: string | null; messages: Message[] }

/** A chat shared by link: a read-only, redacted transcript. No socket, so nothing can be sent. */
export default function SharedChatPage({ params }: { params: Promise<{ orgId: string; token: string }> }) {
  const { orgId, token } = use(params);
  const [chat, setChat] = useState<SharedChat | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    fetch(`/api/shared-chats/${encodeURIComponent(orgId)}/${encodeURIComponent(token)}`, { cache: 'no-store' })
      .then(async res => {
        if (res.status === 401) {
          window.location.href = `/sign-in?callbackUrl=${encodeURIComponent(window.location.pathname)}`;
          return;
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
      <p className="mt-1 mb-6 text-xs text-muted-foreground">Shared from Aurora. Read-only; recognised secrets are redacted.</p>
      <div className="space-y-1">
        {chat.messages.map((m, i) => (
          <MessageItem key={m.id} message={m} onUpdateMessage={updateMessage} allMessages={chat.messages} messageIndex={i} />
        ))}
      </div>
    </main>
  );
}
