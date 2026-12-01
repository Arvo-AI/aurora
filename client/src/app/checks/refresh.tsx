'use client';

import { useEffect, useState } from 'react';
import { HeaderButton } from '@/components/page/PageShell';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { refreshRunning, type Change, type RefreshState } from './types';

function elapsed(since: string | null, now: number): string {
  if (!since) return '';
  const seconds = Math.max(0, Math.floor((now - new Date(since).getTime()) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}

function counts(changes: NonNullable<RefreshState['changes']>): string {
  return [
    [changes.added.length, 'added'], [changes.removed.length, 'removed'], [changes.fixed.length, 'fixed'],
    [changes.worth_removing.length, 'suggested for deletion'],
  ].filter(([n]) => n).map(([n, word]) => `${n} ${word}`).join(', ');
}

function ChangeList({ label, items }: { readonly label: string; readonly items: readonly Change[] }) {
  if (!items.length) return null;
  return (
    <div>
      <p className="mb-1.5 text-[11px] uppercase tracking-wide text-zinc-600">{label} · {items.length}</p>
      <ul className="space-y-2">
        {items.map((item) => (
          <li key={item.id} className="text-xs">
            <p className="text-zinc-200">{item.title ?? item.name} <span className="text-zinc-500">· {item.asset}</span></p>
            {item.reason && <p className="mt-0.5 text-zinc-500">{item.reason}</p>}
          </li>
        ))}
      </ul>
    </div>
  );
}

/**
 * Rebuild: starts Aurora's scan now. It audits the monitors that exist (fixes
 * or removes what no longer works) and adds monitors for what nothing watches.
 * Beside the button: the scan in flight, or what the last one changed.
 *
 * It is not called Refresh: the cycle icon in the list is what re-runs the
 * monitors. This one rebuilds the set of monitors itself.
 */
export function Refresh({ refresh, canEdit, onStarted }: {
  readonly refresh: RefreshState | undefined;
  readonly canEdit: boolean;
  readonly onStarted: () => void;
}) {
  const [starting, setStarting] = useState(false);
  const [problem, setProblem] = useState('');
  const [open, setOpen] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const running = refreshRunning(refresh);

  // The clock next to "Refreshing" ticks while a scan is going.
  useEffect(() => {
    if (!running) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [running]);

  const start = async () => {
    setStarting(true);
    setProblem('');
    try {
      const res = await fetch('/api/detection/refresh', { method: 'POST', credentials: 'include' });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(typeof body.error === 'string' ? body.error : 'Could not start a rebuild.');
      }
      onStarted();
    } catch (e) {
      setProblem(e instanceof Error ? e.message : 'Could not start a rebuild.');
    } finally {
      setStarting(false);
    }
  };

  const run = refresh?.run ?? null;
  const changes = refresh?.changes ?? null;
  const finished = run && !running;
  const failed = finished && run.status !== 'success';

  const when = run ? formatTimeAgo(run.completed_at ?? run.started_at ?? '') : '';
  const changed = changes ? counts(changes) : '';
  // What can be opened: a run that changed something, or one that failed.
  let summary: string | null = null;
  // What is only said. "Nothing changed" is said only of a run started here: a
  // scan from before runs recorded their changes would read the same way.
  let note: string | null = null;
  if (finished && failed) summary = 'The last rebuild did not finish';
  else if (finished && changed) summary = `Rebuilt ${when}: ${changed}`;
  else if (finished && run.by_page) note = `Rebuilt ${when}: nothing changed`;
  else if (finished) note = `Last scan ${when}`;

  return (
    <>
      {problem && <span className="max-w-xs truncate text-xs text-red-400" title={problem}>{problem}</span>}
      {note && !problem && <span className="text-xs text-zinc-500">{note}</span>}
      {summary && !problem && (
        <button
          type="button"
          onClick={() => setOpen(true)}
          className={`text-xs underline-offset-2 hover:underline ${failed ? 'text-amber-400' : 'text-zinc-500 hover:text-zinc-300'}`}
        >
          {summary}
        </button>
      )}
      {canEdit && (
        <HeaderButton
          onClick={start}
          disabled={running || starting || refresh?.available === false}
          title={refresh?.available === false
            ? 'The Monitoring Coverage Scan is turned off for this organization'
            : 'Aurora checks every monitor (fixes or removes what no longer works) and adds monitors for what nothing watches'}
        >
          {running ? `Rebuilding ${elapsed(run?.started_at ?? null, now)}` : 'Rebuild'}
        </HeaderButton>
      )}

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-h-[80vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{failed ? 'The last rebuild did not finish' : 'What the last rebuild changed'}</DialogTitle>
            <DialogDescription>
              {run?.completed_at || run?.started_at ? `${formatTimeAgo(run.completed_at ?? run.started_at ?? '')}. ` : ''}
              {failed ? (run?.error || 'The scan ended with an error.') : `${changed.charAt(0).toUpperCase()}${changed.slice(1)}.`}
            </DialogDescription>
          </DialogHeader>
          {changes && (
            <div className="space-y-5">
              <ChangeList label="Added" items={changes.added} />
              <ChangeList label="Removed" items={changes.removed} />
              <ChangeList label="Fixed" items={changes.fixed} />
              <ChangeList label="Aurora suggests deleting (yours to decide)" items={changes.worth_removing} />
            </div>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
