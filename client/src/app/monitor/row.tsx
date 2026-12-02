'use client';

import { useState } from 'react';
import Link from 'next/link';
import { ArrowUpRight, ChevronDown, ChevronRight, RefreshCw, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { LIST_ROW, LIST_ROW_HOVER, RowText } from '@/components/ui/list';
import { PriorityTag, Tag, type Tone } from '@/components/ui/tag';
import { every, healthyCondition, lastChecked, valueLine } from './plain';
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
// Whether a monitor that found a problem opens an incident is Aurora's call, said in a sentence.
// 'problem' is one word for both kinds: a number monitor whose last run broke its
// condition, and a question whose last answer found a problem.
export type Health = 'ok' | 'problem' | 'error' | 'stale' | 'pending' | 'paused' | 'retired';

export const HEALTH_LABEL: Record<Health, string> = {
  ok: 'OK', problem: 'Problem', error: 'Monitor failed', stale: 'Stale', pending: 'Pending',
  paused: 'Paused', retired: 'Retired',
};

export const HEALTH_TONES: Record<Health, Tone> = {
  ok: 'green', problem: 'red', error: 'amber', stale: 'orange', pending: 'zinc', paused: 'sky', retired: 'zinc',
};

// Sorted high to low, the monitors that need a look come first.
export const HEALTH_RANK: Record<Health, number> = {
  problem: 6, error: 5, stale: 4, paused: 3, pending: 2, ok: 1, retired: 0,
};

export const PRIORITY_LABEL: Record<'any' | Priority, string> = {
  any: 'Any', critical: 'Critical', high: 'High', medium: 'Medium', low: 'Low',
};
export const PRIORITY_RANK: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1 };

/** Column widths: the header row and the rows use the same ones. */
export const COL = {
  monitor: 'min-w-0 flex-1',
  system: 'hidden w-44 shrink-0 sm:block',
  priority: 'w-[4.5rem] shrink-0',
  // Wide enough for the longest status, "Monitor failed", on one line.
  status: 'w-[6.5rem] shrink-0',
  // When it last ran, and right beside it the icon that runs it again.
  checked: 'w-36 shrink-0',
  end: 'flex w-7 shrink-0 justify-center',
} as const;

const HEALTH_HINTS: Record<Health, string> = {
  ok: 'The last run was healthy',
  problem: 'The last run found the problem this monitor looks for',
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
  if (check.last_status === 'fail') return 'problem';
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

/** A monitor's own page, or a question's. */
export function monitorHref(id: string): string {
  return `/monitor/${encodeURIComponent(id)}`;
}

/** What a monitor is called and the line under it. Until Aurora has written a title: the name and what it catches. */
export function headline(check: Check): { title: string; line: string } {
  return { title: check.title ?? check.name, line: check.title ? valueLine(check) : check.prediction };
}

/** When a monitor last ran, in words, and the colour they take. A run someone asked for speaks first. */
export function checkedWords(check: Check, runState: RunState, runError: string): readonly [string, string] {
  if (runError) return [runError, 'text-red-400'];
  if (runState === 'running') return ['running now...', 'text-zinc-500'];
  if (runState === 'late') return ['no result yet', 'text-amber-400'];
  const ago = check.last_run_at ? formatTimeAgo(check.last_run_at) : '';
  return [lastChecked(check, ago), healthOf(check) === 'stale' ? 'text-orange-400' : 'text-zinc-500'];
}

/** A monitor's status, in the tag its row shows. */
export function CheckStatus({ check }: { readonly check: Check }) {
  const health = healthOf(check);
  return <Tag tone={HEALTH_TONES[health]} title={HEALTH_HINTS[health]}>{HEALTH_LABEL[health]}</Tag>;
}

/** The cycle icon beside a last-checked time: run this monitor, or ask this question, now. */
export function CycleButton({ label, title, disabled, spinning, onClick }: {
  readonly label: string;
  readonly title?: string;
  readonly disabled: boolean;
  readonly spinning: boolean;
  readonly onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      aria-label={label}
      title={title ?? label}
      className="shrink-0 rounded p-1 text-zinc-500 transition-colors hover:bg-zinc-800/60 hover:text-zinc-200 disabled:cursor-default disabled:hover:bg-transparent disabled:hover:text-zinc-500"
    >
      <RefreshCw className={`h-3.5 w-3.5 ${spinning ? 'animate-spin' : ''}`} />
    </button>
  );
}

/** The link from an open row to the page that monitor, or question, has to itself. */
export function OpenPageLink({ id, what }: { readonly id: string; readonly what: 'monitor' | 'question' }) {
  return (
    <Button variant="outline" size="sm" asChild className="gap-1.5 text-zinc-300">
      <Link href={monitorHref(id)} title={`Open this ${what} on its own page`}>
        Open
        <ArrowUpRight className="h-3.5 w-3.5" />
      </Link>
    </Button>
  );
}

/** A change to one monitor from a button: resume it, or rank it. */
function useCheckPost(check: Check, onChanged: () => void) {
  const [saving, setSaving] = useState(false);
  const [problem, setProblem] = useState('');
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
  return { saving, problem, post };
}

/**
 * The buttons at the end of a monitor or a question: the ones passed in, then the
 * trash can, which asks before it deletes.
 *
 * Deleting stops it and takes it off the list. Its record is kept underneath, and
 * Aurora's memory is told a person deleted it. It is not a ban.
 */
export function EndButtons({ what, retireUrl, canDelete, onDeleted, problem = '', children }: {
  readonly what: 'monitor' | 'question';
  readonly retireUrl: string;
  readonly canDelete: boolean;
  readonly onDeleted: () => void;
  /** What went wrong with one of the buttons passed in, or ''. */
  readonly problem?: string;
  readonly children?: React.ReactNode;
}) {
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [failed, setFailed] = useState('');

  const remove = async () => {
    setDeleting(true);
    setFailed('');
    try {
      const res = await fetch(retireUrl, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason: 'Deleted from the Monitoring page.' }),
      });
      if (!res.ok) throw new Error(String(res.status));
      onDeleted();
    } catch {
      setFailed(`Could not delete this ${what}.`);
    } finally {
      setDeleting(false);
      setConfirming(false);
    }
  };

  if (confirming) {
    return (
      <div className="flex items-center gap-2">
        <span className="text-xs text-zinc-400">
          {what === 'monitor' ? 'Delete this monitor? It stops running and leaves the list.' : 'Delete this question? Aurora stops asking it.'}
        </span>
        <Button variant="destructive" size="sm" disabled={deleting} onClick={remove}>
          {deleting ? 'Deleting...' : `Delete ${what}`}
        </Button>
        <Button variant="outline" size="sm" disabled={deleting} onClick={() => setConfirming(false)}>
          Cancel
        </Button>
      </div>
    );
  }
  return (
    <div className="flex items-center gap-2">
      {(failed || problem) && <span className="text-xs text-red-400">{failed || problem}</span>}
      {children}
      {canDelete && (
        <Button
          variant="outline" size="sm" onClick={() => setConfirming(true)}
          aria-label={`Delete this ${what}`} title={`Delete this ${what}`}
          className="px-2.5 text-zinc-400 hover:border-red-500/40 hover:bg-red-500/10 hover:text-red-400"
        >
          <Trash2 className="h-4 w-4" />
        </Button>
      )}
    </div>
  );
}

function ResumeButton({ saving, onClick }: { readonly saving: boolean; readonly onClick: () => void }) {
  return (
    <Button
      variant="outline" size="sm" disabled={saving} onClick={onClick}
      title="It runs again on its schedule, with your access."
    >
      {saving ? 'Saving...' : 'Resume this monitor'}
    </Button>
  );
}

/** The words a status is said in, in the colour of its tag. */
export const STANDING_LOOK: Record<Health, string> = {
  ok: 'text-green-400', problem: 'text-red-400', error: 'text-amber-400', stale: 'text-orange-400',
  pending: 'text-zinc-300', paused: 'text-sky-400', retired: 'text-zinc-400',
};

/** Whether all is well with a monitor, in a sentence: what an open row says under Status. */
function standing(check: Check): { head: string; rest: string } {
  switch (healthOf(check)) {
    case 'ok': return { head: 'Everything is good.', rest: valueLine(check) };
    case 'problem': return { head: 'It found a problem.', rest: valueLine(check) };
    case 'error': return {
      head: 'The monitor failed.',
      rest: 'It could not run, so it cannot say whether there is a problem. Open it to see what went wrong.',
    };
    case 'stale': return { head: 'Out of date.', rest: staleWords(check) };
    case 'paused': return { head: 'Paused.', rest: check.paused_reason ?? '' };
    case 'retired': return { head: 'Deleted.', rest: check.retired_reason ?? '' };
    default: return { head: 'Not run yet.', rest: '' };
  }
}

/**
 * What an open row says, and no more: what the monitor watches, and whether all is
 * well. Everything else about it is on its own page.
 */
export function CheckSummary({ check, canEdit, onChanged }: {
  readonly check: Check;
  readonly canEdit: boolean;
  readonly onChanged: () => void;
}) {
  const { saving, problem, post } = useCheckPost(check, onChanged);
  const editable = canEdit && check.state !== 'retired';
  const { head, rest } = standing(check);

  return (
    <div className="space-y-4 border-t border-zinc-800/60 px-2 pb-5 pt-4">
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <Field label="What it watches">{check.prediction}</Field>
        <Field label="Status">
          <span className={STANDING_LOOK[healthOf(check)]}>{head}</span>{rest ? ` ${rest}` : ''}
        </Field>
      </div>
      <div className="flex justify-end">
        <EndButtons
          what="monitor" retireUrl={`/api/detection/checks/${check.id}/retire`}
          canDelete={editable} onDeleted={onChanged} problem={problem}
        >
          {editable && check.paused_reason && <ResumeButton saving={saving} onClick={() => post('resume')} />}
          <OpenPageLink id={check.id} what="monitor" />
        </EndButtons>
      </div>
    </div>
  );
}

/**
 * Everything else a monitor says about itself, for its own page. The page shows the
 * system, the schedule, the command and the runs itself, so they are not repeated here.
 */
export function CheckAbout({ check, canEdit, onChanged, onDeleted }: {
  readonly check: Check;
  readonly canEdit: boolean;
  readonly onChanged: () => void;
  readonly onDeleted: () => void;
}) {
  const { saving, problem, post } = useCheckPost(check, onChanged);
  const health = healthOf(check);
  const origin = ORIGIN_WORDS[check.origin?.kind ?? ''] ?? 'Origin not recorded';
  const live = check.state !== 'retired';
  const editable = canEdit && live;

  return (
    <div className="space-y-4">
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
        <Field label="What it watches">{check.prediction}</Field>
        <Field label="Healthy when">{healthyCondition(check)}</Field>
        <Field label="When it fires">{onFiring(check)}</Field>
        <Field label="Why it exists">
          {origin}{check.origin?.ref ? ` (${check.origin.ref})` : ''}
        </Field>
        <Field label="Priority">
          {editable ? (
            <PriorityPicker check={check} disabled={saving} onPick={(priority) => post('priority', { priority })} />
          ) : (
            check.priority ? PRIORITY_LABEL[check.priority] : 'Not set yet'
          )}
        </Field>
        {check.retired_reason && <Field label="Deleted because">{check.retired_reason}</Field>}
        <Field label="Name">{check.name}</Field>
        <Field label="Kind">{check.pattern} · {check.provider}{check.target ? ` (${check.target})` : ''}</Field>
        <Field label="Record">
          {check.run_count} {check.run_count === 1 ? 'run' : 'runs'} · {check.fail_count} failing · {check.error_count} errors · revision {check.revision}
        </Field>
        <Field label="When it fired">{check.hit_count} real · {check.false_fire_count} false</Field>
      </div>

      {check.paused_reason && live && (
        <p className="text-xs text-sky-400">Paused. {check.paused_reason}</p>
      )}
      {check.consecutive_errors >= 3 && (
        <p className="text-xs text-amber-400">
          This monitor has not been able to run {check.consecutive_errors} times in a row. An error is never counted as healthy.
        </p>
      )}

      {editable && (
        <div className="flex justify-end">
          <EndButtons
            what="monitor" retireUrl={`/api/detection/checks/${check.id}/retire`}
            canDelete onDeleted={onDeleted} problem={problem}
          >
            {check.paused_reason && <ResumeButton saving={saving} onClick={() => post('resume')} />}
          </EndButtons>
        </div>
      )}
    </div>
  );
}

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
  const health = healthOf(check);
  const running = runState === 'running';
  const Chevron = open ? ChevronDown : ChevronRight;
  const { title, line } = headline(check);
  const live = check.state !== 'retired';
  const [checked, checkedLook] = checkedWords(check, runState, runError);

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
          <CheckStatus check={check} />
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
          <CycleButton
            label="Run this monitor now"
            title={check.paused_reason ? 'Paused. Resume it first.' : 'Run this monitor now'}
            disabled={running || Boolean(check.paused_reason)}
            spinning={running}
            onClick={() => onRun(check)}
          />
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

      {open && <CheckSummary check={check} canEdit={canEdit} onChanged={onChanged} />}
    </div>
  );
}
