import { useEffect, useRef } from 'react';
import { Message } from '@/app/chat/types';
import { useChatHistory } from '@/hooks/useChatHistory';
import { awaitsLateReply, holdsAwaitedRun, lateReplies, lateReplyCame, nextLookMs } from '@/lib/late-reply';

/**
 * Show a message Aurora adds to the open chat by itself. A chat is otherwise only read again
 * when the person sends something, so the result of a run started here would wait for a reload.
 * Paused while a turn is going, and picked up again after it.
 */
export function useLateReply(sessionId: string | null, messages: Message[], isSending: boolean,
                             onMessagesLoaded: (messages: Message[]) => void) {
  const { loadSession } = useChatHistory();
  const shownFor = useRef<string | null>(null);
  // How many results the page shows, for the look that is under way.
  const shown = useRef(0);
  shown.current = lateReplies(messages);
  // What the page shows, for the same look: it names the run that is awaited.
  const page = useRef(messages);
  page.current = messages;
  const at = isSending ? -1 : awaitsLateReply(messages);
  const key = sessionId && at >= 0 ? `${sessionId}:${at}` : null;

  useEffect(() => {
    if (!key || !sessionId || shownFor.current === key) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    // The message count at which the stored chat was last read and did not hold the result.
    let looked: number | null = null;
    const began = Date.now();
    const look = async () => {
      const status = await fetch(`/api/chat-sessions/${sessionId}/status`);
      const count = status.ok ? Number((await status.json()).message_count) : null;
      if (cancelled || count === null || count === looked) return;
      // The count also rises when the turn itself is saved, so the stored chat says whether this is the result.
      const stored = await fetch(`/api/chat-sessions/${sessionId}`, { cache: 'no-store' });
      if (cancelled || !stored.ok) return;
      const saved = (await stored.json()).messages ?? [];
      // Saving that turn raises the count, so the next look reads the chat again.
      if (!holdsAwaitedRun(saved, page.current)) { looked = count; return; }
      const came = lateReplyCame(saved, page.current);
      // The result of an earlier run can arrive while this one is awaited: it is shown, and the wait goes on.
      if (!came && lateReplies(saved) <= shown.current) { looked = count; return; }
      // A load that fails leaves everything as it was: the next look tries again.
      const session = await loadSession(sessionId);
      if (cancelled || !session?.messages?.length) return;
      if (came) shownFor.current = key;
      else looked = count;
      onMessagesLoaded(session.messages as Message[]);
    };
    const lookAgain = async () => {
      try {
        await look();
      } catch {
        // The next look asks again.
      }
      const wait = cancelled || shownFor.current === key ? null : nextLookMs(Date.now() - began);
      if (wait !== null) timer = setTimeout(lookAgain, wait);
    };
    // Not at once: the turn that started the run is saved first.
    timer = setTimeout(lookAgain, nextLookMs(0) ?? 0);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [key, sessionId, loadSession, onMessagesLoaded]);
}
