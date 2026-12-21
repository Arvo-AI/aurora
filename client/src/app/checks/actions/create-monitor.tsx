'use client';

import { useEffect, useState } from 'react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { NOTIFY_MAKER_OPTIONS, notifyMakerHelp, type NotifyMaker } from './types';

const MAX_CHARS = 500;
const MIN_CHARS = 5;
const NAME_CHARS = 80;
const MIN_SECONDS = 300;
const UNIT_SECONDS = { minutes: 60, hours: 3600, days: 86400 } as const;
type Unit = keyof typeof UNIT_SECONDS;

/**
 * Create monitor: one box and how often. The person says what to watch and it
 * becomes a read-only Action that runs on that schedule.
 */
export function CreateMonitorDialog({ open, initialText, onClose, onRequested }: {
  readonly open: boolean;
  /** Filled in when someone tries a request again. */
  readonly initialText: string;
  readonly onClose: () => void;
  readonly onRequested: () => void;
}) {
  const [text, setText] = useState(initialText);
  const [every, setEvery] = useState('1');
  const [unit, setUnit] = useState<Unit>('hours');
  const [notifyMe, setNotifyMe] = useState<NotifyMaker>('off');
  const [sending, setSending] = useState(false);
  const [problem, setProblem] = useState('');

  useEffect(() => {
    if (open) {
      setText(initialText);
      setProblem('');
      setEvery('1');
      setUnit('hours');
      setNotifyMe('off');
    }
  }, [open, initialText]);

  const wanted = text.trim();
  const seconds = Math.round(Number(every) * UNIT_SECONDS[unit]);
  const usable = wanted.length >= MIN_CHARS && wanted.length <= MAX_CHARS && seconds >= MIN_SECONDS;

  const send = async () => {
    if (!usable || sending) return;
    setSending(true);
    setProblem('');
    try {
      const res = await fetch('/api/actions', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: wanted.slice(0, NAME_CHARS),
          instructions: wanted,
          trigger_type: 'on_schedule',
          trigger_config: { interval_seconds: seconds, monitor: true, ...(notifyMe === 'off' ? {} : { notify_maker: notifyMe }) },
          mode: 'ask',
        }),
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
          <div className="mt-3 flex items-center gap-2">
            <label htmlFor="monitor-every" className="text-xs font-medium text-zinc-400">Run every</label>
            <Input
              id="monitor-every" type="number" min={1} value={every}
              onChange={(e) => setEvery(e.target.value)}
              className="h-8 w-20 text-sm"
            />
            <Select value={unit} onValueChange={(v) => setUnit(v as Unit)}>
              <SelectTrigger className="h-8 w-28 text-sm" aria-label="Unit"><SelectValue /></SelectTrigger>
              <SelectContent>
                {(Object.keys(UNIT_SECONDS) as Unit[]).map((u) => <SelectItem key={u} value={u}>{u}</SelectItem>)}
              </SelectContent>
            </Select>
          </div>
          <div className="mt-3">
            <div className="flex flex-col items-start gap-1.5">
              <span id="monitor-notify-me" className="text-xs font-medium text-zinc-400">Message me on Slack (you, the creator of this monitor)</span>
              <Select value={notifyMe} onValueChange={(v) => setNotifyMe(v as NotifyMaker)}>
                <SelectTrigger className="h-8 w-auto text-sm" aria-labelledby="monitor-notify-me"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {NOTIFY_MAKER_OPTIONS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
                </SelectContent>
              </Select>
            </div>
            <p className="mt-1 text-xs text-zinc-500">{notifyMakerHelp(notifyMe, 'you')}</p>
          </div>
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
