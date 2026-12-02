'use client';

import { useEffect, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';

const MAX_CHARS = 500;
const MIN_CHARS = 5;

/**
 * Create monitor: one box. The person says what to watch and Aurora writes the
 * monitor in the background, with the same checks on the command a chat gets.
 */
export function CreateMonitorDialog({ open, initialText, onClose, onRequested }: {
  readonly open: boolean;
  /** Filled in when someone tries a request again. */
  readonly initialText: string;
  readonly onClose: () => void;
  readonly onRequested: () => void;
}) {
  const [text, setText] = useState(initialText);
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState('');

  useEffect(() => {
    if (open) {
      setText(initialText);
      setProblem('');
    }
  }, [open, initialText]);

  const wanted = text.trim();
  const usable = wanted.length >= MIN_CHARS && wanted.length <= MAX_CHARS;

  const send = async () => {
    if (!usable || sending) return;
    setSending(true);
    setProblem('');
    try {
      const res = await fetch('/api/detection/checks/request', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: wanted }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(typeof body.error === 'string' ? body.error : 'Could not send this to Aurora.');
      }
      onRequested();
      onClose();
    } catch (e) {
      setProblem(e instanceof Error ? e.message : 'Could not send this to Aurora.');
    } finally {
      setSending(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next && !sending) onClose(); }}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Create monitor</DialogTitle>
          <DialogDescription>
            Say what to watch in a sentence. Aurora finds the system, writes the monitor and adds it to this list.
          </DialogDescription>
        </DialogHeader>
        <div>
          <label htmlFor="monitor-request" className="mb-1.5 block text-xs font-medium text-zinc-400">What should Aurora watch?</label>
          <textarea
            id="monitor-request"
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) void send(); }}
            maxLength={MAX_CHARS}
            rows={3}
            autoFocus
            placeholder="Tell me if the staging database runs low on disk space"
            className="w-full resize-none rounded-md border border-zinc-700/50 bg-zinc-800/50 px-3 py-2 text-sm text-zinc-100 placeholder-zinc-600 focus:outline-none focus:ring-1 focus:ring-zinc-600"
          />
          {problem && <p className="mt-2 text-xs text-red-400">{problem}</p>}
        </div>
        <DialogFooter>
          <Button variant="outline" size="sm" disabled={sending} onClick={onClose}>Cancel</Button>
          <Button size="sm" disabled={!usable || sending} onClick={send}>
            {sending ? 'Sending...' : 'Create monitor'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
