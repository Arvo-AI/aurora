'use client';

import { useState } from 'react';
import { ChevronDown, ChevronRight, RefreshCw, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { LIST_ROW, LIST_ROW_HOVER, RowText } from '@/components/ui/list';
import { PriorityTag, Tag, type Tone } from '@/components/ui/tag';
import { every, healthyCondition, lastChecked, lastValue, valueLine } from './plain';
import { PRIORITIES, type Check, type Priority } from './types';

const ORIGIN_WORDS: Record<string, string> = {
  incident: 'Written after an incident',
  miss: 'Written after a problem Aurora missed',
  graph: 'Default monitor for this kind of system',
  explore: 'Aurora noticed something while exploring',
  gap: 'Nothing else was monitoring this',
  person: 'Someone asked Aurora to watch this',
};

// What the badge shows is the monitor's health, in the words any monitor uses.
// Whether a firing monitor opens an incident is Aurora's call, said in a sentence.
export type Health = 'ok' | 'firing' | 'error' | 'stale' | 'pending' | 'paused' | 'retired';

export const HEALTH_LABEL: Record<Health, string> = {
  ok: 'OK', firing: 'Firing', error: 'Error', stale: 'Stale', pending: 'Pending', paused: 'Paused', retired: 'Retired',
};

export const HEALTH_TONES: Record<Health, Tone> = {
  ok: 'green', firing: 'red', error: 'amber', stale: 'orange', pending: 'zinc', paused: 'sky', retired: 'zinc',
};

// Sorted high to low, the monitors that need a look come first.
export const HEALTH_RANK: Record<Health, number> = { firing: 6, error: 5, stale: 4, paused: 3, pending: 2, ok: 1, retired: 0 };

export const PRIORITY_LABEL: Record<'any' | Priority, string> = {
  any: 'Any', critical: 'Critical', high: 'High', medium: 'Medium', low: 'Low',
};
export const PRIORITY_RANK: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1 };

/** Column widths: the header row and the rows use the same ones. */
export const COL = {
  monitor: 'min-w-0 flex-1',
  system: 'hidden w-44 shrink-0 sm:block',
  priority: 'w-[4.5rem] shrink-0',
  status: 'w-[4.5rem] shrink-0',
  // When it last ran, and right beside it the icon that runs it again.
  checked: 'w-36 shrink-0',
  end: 'flex w-7 shrink-0 justify-center',
} as const;

const HEALTH_HINTS: Record<Health, string> = {
  ok: 'The last run was healthy',
  firing: 'The last run found the problem this monitor looks for',
  error: 'The monitor itself could not run or could not read its output',
  stale: 'It has not run when it should have, so its last result may no longer be true',
  pending: 'Not run yet',
  paused: 'Not running until an editor resumes it',
  retired: 'No longer runs',
};

export function healthOf(check: Check): Health {
  if (check.state === 'retired') return 'retired';
  if (check.paused_reason) return 'paused';
  // Before the last result: a result that is too old says nothing about now.
  if (check.stale) return 'stale';
  if (check.last_status === 'fail') return 'firing';
  if (check.last_status === 'error') return 'error';
  return check.last_status === 'pass' ? 'ok' : 'pending';
}

function onFiring(check: Check): string {
  if (check.state === 'proven' && check.person_vouched) return 'Opens an incident when it fires, because a person asked for it';
  if (check.state === 'proven') return 'Opens an incident when it fires';
  if (check.state === 'silent') return 'Records only for now. Aurora starts opening incidents from it once its record shows it is right';
  return 'Stopped';
}

function staleWords(check: Check): string {
  const should = `It should run ${every(check.interval_seconds)}`;
  if (!check.last_run_at) return `${should} and has never run.`;
  return `${should} and last ran ${formatTimeAgo(check.last_run_at)}. What it shows may no longer be true.`;
}

export function Field({ label, children }: { readonly label: string; readonly children: React.ReactNode }) {
  return (
    <div>
      <p className="text-[11px] uppercase tracking-wide text-zinc-600 mb-1">{label}</p>
      <div className="text-xs text-zinc-300">{children}</div>
    </div>
  );
}

function PriorityPicker({ check, disabled, onPick }: {
  readonly check: Check;
  readonly disabled: boolean;
  readonly onPick: (priority: Priority) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1">
      {PRIORITIES.map((priority) => {
        const on = check.priority === priority;
        return (
          <button
            key={priority}
            type="button"
            aria-pressed={on}
            disabled={disabled}
            onClick={() => { if (!on) onPick(priority); }}
            className={`rounded-md px-1.5 py-1 text-xs font-medium transition-colors ${
              on ? 'bg-zinc-700/80 text-zinc-100' : 'text-zinc-500 hover:bg-zinc-800/60 hover:text-zinc-300'
            }`}
          >
            {PRIORITY_LABEL[priority]}
          </button>
        );
      })}
      {check.priority && (
        <span className="ml-1 text-[11px] text-zinc-600">{check.priority_by_person ? 'set by a person' : 'set by Aurora'}</span>
      )}
    </div>
  );
}

/** Where a run a person asked for stands: asked and waiting, or asked long ago with nothing back. */
export type RunState = 'idle' | 'running' | 'late';

export function CheckRow({ check, canEdit, runState, runError, onRun, onChanged }: {
  readonly check: Check;
  readonly canEdit: boolean;
  readonly runState: RunState;
  /** Why the run this person asked for could not start, or ''. */
  readonly runError: string;
  /** Run this monitor now. */
  readonly onRun: (check: Check) => void;
  readonly onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [details, setDetails] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [problem, setProblem] = useState('');
  const [saving, setSaving] = useState(false);
  const health = healthOf(check);
  const running = runState === 'running';

  const post = async (what: 'resume' | 'priority', body?: object) => {
    setSaving(true);
    setProblem('');
    try {
      const res = await fetch(`/api/detection/checks/${check.id}/${what}`, {
        method: 'POST',
        credentials: 'include',
        ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
      });
      if (!res.ok) throw new Error(String(res.status));
      onChanged();
    } catch {
      setProblem('Could not change this monitor.');
    } finally {
      setSaving(false);
    }
  };

  // Deleting stops the monitor and takes it off the list. Its record is kept
  // underneath, and Aurora's memory is told a person deleted it. It is not a ban.
  const remove = async () => {
    setDeleting(true);
    setProblem('');
    try {
      const res = await fetch(`/api/detection/checks/${check.id}/retire`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason: 'Deleted from the Monitoring page.' }),
      });
      if (!res.ok) throw new Error(String(res.status));
      onChanged();
    } catch {
      setProblem('Could not delete this monitor.');
    } finally {
      setDeleting(false);
      setConfirming(false);
    }
  };

  const origin = ORIGIN_WORDS[check.origin?.kind ?? ''] ?? 'Origin not recorded';
  const Chevron = open ? ChevronDown : ChevronRight;
  const DetailsChevron = details ? ChevronDown : ChevronRight;
  // Until Aurora has written a title, the row says what it always could: the name and what it catches.
  const title = check.title ?? check.name;
  const line = check.title ? valueLine(check) : check.prediction;
  const seen = lastValue(check);
  const ago = check.last_run_at ? formatTimeAgo(check.last_run_at) : '';
  const live = check.state !== 'retired';

  let checked = lastChecked(check, ago);
  let checkedLook = health === 'stale' ? 'text-orange-400' : 'text-zinc-500';
  if (runError) [checked, checkedLook] = [runError, 'text-red-400'];
  else if (running) [checked, checkedLook] = ['running now...', 'text-zinc-500'];
  else if (runState === 'late') [checked, checkedLook] = ['no result yet', 'text-amber-400'];

  return (
    <div>
      {/* Three parts on one line: the row itself (opens it), when it last ran with the icon that
          runs it again, and the chevron (opens it too). The icon is its own button, so it cannot
          sit inside the one that opens the row. */}
      <div className={`${LIST_ROW} ${LIST_ROW_HOVER}`}>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        data-monitor-row
        className="flex min-h-11 min-w-0 flex-1 items-center gap-3 text-left"
      >
        <RowText
          className={COL.monitor}
          title={title}
          snippet={line}
          muted={health === 'retired'}
        />
        <span className={`${COL.system} truncate text-zinc-500`}>{check.asset}</span>
        <span className={COL.priority}>
          {check.priority ? <PriorityTag priority={check.priority} /> : <span className="text-xs text-zinc-700">—</span>}
        </span>
        <span className={`${COL.status} ${health === 'retired' ? 'opacity-60' : ''}`}>
          <Tag tone={HEALTH_TONES[health]} title={HEALTH_HINTS[health]}>{HEALTH_LABEL[health]}</Tag>
        </span>
      </button>
      {/* The time and its icon read as one thing: "3m ago", and the way to make it "just now". */}
      <span className={`${COL.checked} flex items-center justify-end gap-1.5`}>
        {/* Clicking the time opens the row like the rest of the line; the chevron is the keyboard's way in. */}
        <button
          type="button"
          tabIndex={-1}
          onClick={() => setOpen(!open)}
          className={`min-w-0 cursor-pointer truncate text-xs tabular-nums ${checkedLook}`}
          title={runError || `Runs ${every(check.interval_seconds)}`}
        >
          {checked}
        </button>
        {canEdit && live && (
          <button
            type="button"
            onClick={() => onRun(check)}
            disabled={running || Boolean(check.paused_reason)}
            aria-label="Run this monitor now"
            title={check.paused_reason ? 'Paused. Resume it first.' : 'Run this monitor now'}
            className="shrink-0 rounded p-1 text-zinc-500 transition-colors hover:bg-zinc-800/60 hover:text-zinc-200 disabled:cursor-default disabled:hover:bg-transparent disabled:hover:text-zinc-500"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${running ? 'animate-spin' : ''}`} />
          </button>
        )}
      </span>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        tabIndex={-1}
        aria-hidden="true"
        className="flex min-h-11 shrink-0 items-center"
      >
        <span className={COL.end}><Chevron className="h-4 w-4 text-zinc-600" /></span>
      </button>
      </div>

      {open && (
        <div className="space-y-4 border-t border-zinc-800/60 px-2 pb-5 pt-4">
          {health === 'stale' && <p className="text-xs text-orange-400">Stale. {staleWords(check)}</p>}
          {check.changed_by_aurora && live && (
            <p className="text-xs text-zinc-400">
              Aurora changed this monitor {formatTimeAgo(check.changed_by_aurora.at)}
              {check.changed_by_aurora.reason ? `: ${check.changed_by_aurora.reason}` : '.'}
            </p>
          )}
          {check.removal_suggested && live && (
            <p className="text-xs text-amber-400">Aurora suggests deleting this monitor: {check.removal_suggested}</p>
          )}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <Field label="What it catches">{check.prediction}</Field>
            <Field label="System">{check.asset}</Field>
            <Field label="Healthy when">{healthyCondition(check)}</Field>
            {check.last_observed !== undefined && (
              <Field label="Last value">{seen ?? 'Not run yet'}</Field>
            )}
            <Field label="Runs">
              {every(check.interval_seconds)} · {check.last_run_at ? `last ran ${ago}` : 'has not run yet'}
            </Field>
            <Field label="When it fires">{onFiring(check)}</Field>
            <Field label="Why it exists">
              {origin}{check.origin?.ref ? ` (${check.origin.ref})` : ''}
            </Field>
            <Field label="Priority">
              {canEdit && live ? (
                <PriorityPicker check={check} disabled={saving} onPick={(priority) => post('priority', { priority })} />
              ) : (
                check.priority ? PRIORITY_LABEL[check.priority] : 'Not set yet'
              )}
            </Field>
            {check.retired_reason && <Field label="Deleted because">{check.retired_reason}</Field>}
          </div>

          {/* One line: Details on the left, the trash can on the right, bottoms aligned. */}
          <div className="flex min-h-9 items-end justify-between gap-3">
            <button
              type="button"
              onClick={() => setDetails(!details)}
              aria-expanded={details}
              className="-ml-0.5 flex items-center gap-1 pb-0.5 text-xs text-zinc-500 transition-colors hover:text-zinc-300"
            >
              <DetailsChevron className="h-3.5 w-3.5" />
              Details
            </button>
            {canEdit && live && (
              <div className="flex items-center gap-2">
                {confirming ? (
                  <>
                    <span className="text-xs text-zinc-400">Delete this monitor? It stops running and leaves the list.</span>
                    <Button variant="destructive" size="sm" disabled={deleting} onClick={remove}>
                      {deleting ? 'Deleting...' : 'Delete monitor'}
                    </Button>
                    <Button variant="outline" size="sm" disabled={deleting} onClick={() => setConfirming(false)}>
                      Cancel
                    </Button>
                  </>
                ) : (
                  <>
                    {problem && <span className="text-xs text-red-400">{problem}</span>}
                    {check.paused_reason && (
                      <Button
                        variant="outline" size="sm" disabled={saving} onClick={() => post('resume')}
                        title="It runs again on its schedule, with your access."
                      >
                        {saving ? 'Saving...' : 'Resume this monitor'}
                      </Button>
                    )}
                    <Button
                      variant="outline" size="sm" onClick={() => setConfirming(true)}
                      aria-label="Delete this monitor" title="Delete this monitor"
                      className="px-2.5 text-zinc-400 hover:border-red-500/40 hover:bg-red-500/10 hover:text-red-400"
                    >
                      <Trash2 className="h-4 w-4" />
                    </Button>
                  </>
                )}
              </div>
            )}
          </div>

          {details && (
            <div className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                <Field label="Name">{check.name}</Field>
                <Field label="Kind">{check.pattern} · {check.provider}{check.target ? ` (${check.target})` : ''}</Field>
                <Field label="Record">
                  {check.run_count} {check.run_count === 1 ? 'run' : 'runs'} · {check.fail_count} failing · {check.error_count} errors · revision {check.revision}
                </Field>
                <Field label="When it fired">{check.hit_count} real · {check.false_fire_count} false</Field>
                {check.last_observed !== undefined && check.last_observed && (
                  <Field label="Last output, as printed">
                    <span className="break-all font-mono text-[11px] text-zinc-400">{check.last_observed}</span>
                  </Field>
                )}
              </div>
              <Field label="Command">
                <pre className="whitespace-pre-wrap break-all font-mono text-[11px] text-zinc-400 bg-zinc-950/60 border border-zinc-800/80 rounded-lg p-3">{check.command}</pre>
              </Field>
            </div>
          )}

          {check.paused_reason && live && (
            <p className="text-xs text-sky-400">Paused. {check.paused_reason}</p>
          )}
          {check.consecutive_errors >= 3 && (
            <p className="text-xs text-amber-400">
              This monitor has not been able to run {check.consecutive_errors} times in a row. An error is never counted as healthy.
            </p>
          )}
        </div>
      )}
    </div>
  );
}
