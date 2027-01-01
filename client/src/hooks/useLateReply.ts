import { useEffect, useRef } from 'react';
import { Message } from '@/app/chat/types';
import { useChatHistory } from '@/hooks/useChatHistory';
import { awaitsLateReply } from '@/lib/late-reply';

const POLL_MS = 10_000;
// A run that sets up monitors is over well within this, whatever it found.
const GIVE_UP_MS = 20 * 60_000;

/**
 * Show a message Aurora adds to the open chat by itself. A chat is otherwise only read again
 * when the person sends something, so the result of a run started here would wait for a reload.
 */
export function useLateReply(sessionId: string | null, messages: Message[], isSending: boolean,
                             onMessagesLoaded: (messages: Message[]) => void) {
  const { loadSession } = useChatHistory();
  const shownFor = useRef<string | null>(null);
  const turn = isSending ? -1 : awaitsLateReply(messages);
  const key = sessionId && turn >= 0 ? `${sessionId}:${turn}` : null;

  useEffect(() => {
    if (!key || !sessionId || shownFor.current === key) return;
    let cancelled = false;
    let known: number | null = null;
    const started = Date.now();
    const count = async (): Promise<number | null> => {
      const res = await fetch(`/api/chat-sessions/${sessionId}/status`);
      return res.ok ? Number((await res.json()).message_count) : null;
    };
    // The count as the turn ends: a run that is over within seconds is then seen at the first tick.
    count().then((now) => { if (!cancelled && known === null) known = now; }).catch(() => {});
    const timer = setInterval(async () => {
      if (cancelled) return;
      if (Date.now() - started > GIVE_UP_MS) { clearInterval(timer); return; }
      try {
        const now = await count();
        if (cancelled || now === null) return;
        if (known === null) { known = now; return; }
        if (now > known) {
          clearInterval(timer);
          shownFor.current = key;
          const session = await loadSession(sessionId);
          if (!cancelled && session?.messages?.length) onMessagesLoaded(session.messages as Message[]);
        }
      } catch {
        // The next tick asks again.
      }
    }, POLL_MS);
    return () => { cancelled = true; clearInterval(timer); };
  }, [key, sessionId, loadSession, onMessagesLoaded]);
}
