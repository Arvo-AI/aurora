'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { ChevronDown, ChevronRight, RefreshCw, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { LIST_ROW, LIST_ROW_HOVER, RowText } from '@/components/ui/list';
import { PriorityTag, Tag } from '@/components/ui/tag';
import { COL, Field, HEALTH_LABEL, HEALTH_TONES, type Health } from './row';
import { NOTIFY_MAKER_OPTIONS, notifyMakerHelp, notifyMakerOf, type NotifyMaker, type Question, type StartedBy } from './types';

/** Why the latest run started before it was due: "Started early by the check orders_ready." */
function startedBy(by: StartedBy): string {
  const names = by.checks.join(', ');
  const noun = by.checks.length === 1 ? 'check' : 'checks';
  if (by.second_look) return 'Started for a second look: a check went off, and the run before this one found nothing.';
  if (by.recovered) return `Started early because the ${noun} ${names} read healthy again.`;
  if (names) return `Started early by the ${noun} ${names}.`;
  if (by.lost?.length) return `Started early because its checks could not reach ${by.lost.join(', ')}.`;
  return 'Started early by a check.';
}

const CHECK_STATES = {
  off: { label: 'Off', tone: 'amber', title: 'It went off and started a run. It can start another once it has read healthy again.' },
  broken: { label: "Can't run", tone: 'amber', title: 'It could not run the last two times or more. Aurora tries to repair it, and says so when the connection it reads through is lost.' },
  paused: { label: 'Paused', tone: 'zinc', title: 'It started two runs that found nothing wrong, so it no longer starts runs.' },
} as const;

/** The health a monitor counts as in the Status filter and in sorting. */
export function questionHealth(q: Question): Health {
  if (!q.enabled) return 'paused';
  if (q.status === 'problem') return 'firing';
  if (q.status === 'ok') return 'ok';
  if (q.status === 'unknown' || q.status === 'error') return 'error';
  return 'pending';
}

/** A system's monitor takes the monitors of its parts with it. */
function deleteQuestion(parts: number): string {
  if (!parts) return 'Delete this monitor? It stops running and leaves the list.';
  const those = parts === 1 ? 'the monitor of its one part' : `the ${parts} monitors of its parts`;
  return `Delete this monitor and ${those}? They stop running and leave the list.`;
}

/** What a row says when it was asked and no look started. */
export const NOT_STARTED = 'Not started. It is already running, or too many runs were started just now.';

/** "every day", "every 15 minutes". */
export function askedAgain(seconds: number): string {
  const unit = (size: number, name: string) => {
    const n = seconds / size;
    return n === 1 ? `every ${name}` : `every ${n} ${name}s`;
  };
  if (seconds > 0 && seconds % 86400 === 0) return unit(86400, 'day');
  if (seconds > 0 && seconds % 3600 === 0) return unit(3600, 'hour');
  if (seconds > 0 && seconds % 60 === 0) return unit(60, 'minute');
  return `every ${seconds} seconds`;
}

export function QuestionRow({ question: q, canEdit, askError = '', onChanged }: {
  readonly question: Question;
  readonly canEdit: boolean;
  /** Why the header's run-everything did not start this one, or ''. */
  readonly askError?: string;
  readonly onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [asking, setAsking] = useState(false);
  const [problem, setProblem] = useState('');
  const [runError, setRunError] = useState('');
  // The Slack message option: what was saved, shown until the list has it too.
  const [notifySaved, setNotifySaved] = useState<NotifyMaker | null>(null);
  const [notifySaving, setNotifySaving] = useState(false);
  useEffect(() => setNotifySaved(null), [q.notify_maker]);
  const notify = notifySaved ?? q.notify_maker;

  const busy = q.running || asking;
  const live = q.state !== 'retired';
  const ago = q.last_run_at ? formatTimeAgo(q.last_run_at) : '';
  const sooner = q.has_checks ? ', and sooner when one of its checks goes off' : '';
  const Chevron = open ? ChevronDown : ChevronRight;

  // The latest result, else the first line of what it watches.
  let line = q.answer || q.question.split('\n')[0];
  if (q.running) line = 'Aurora is looking into this...';

  // No run has finished yet. A part was studied with its system, so its checks run already.
  let statusTag = q.is_part
    ? <Tag tone="blue" title="Its checks run already. Its first full look comes within a day.">Watching</Tag>
    : <Tag tone="zinc" title="Its first run learns what healthy looks like, and its checks are written at the end of it.">Being studied</Tag>;
  if (q.running && (q.is_part || q.session_id)) statusTag = <Tag tone="blue" dot pulse title="Aurora is running this now">Running</Tag>;
  else if (q.running) statusTag = <Tag tone="blue" dot pulse title="Its first run is going: it learns what healthy looks like">Being studied</Tag>;
  else if (!q.enabled) statusTag = <Tag tone={HEALTH_TONES.paused} title="Not running on its schedule. Its last result is kept.">{HEALTH_LABEL.paused}</Tag>;
  else if (q.muted_until) statusTag = <Tag tone={HEALTH_TONES.paused} title={`Opens no incident until ${new Date(q.muted_until).toLocaleString()}.`}>Muted</Tag>;
  else if (q.status === 'problem') statusTag = <Tag tone={HEALTH_TONES.firing} title="The last run found a problem">Problem</Tag>;
  else if (q.status === 'ok') statusTag = <Tag tone={HEALTH_TONES.ok} title="The last run found no problem">OK</Tag>;
  else if (q.status === 'error') statusTag = <Tag tone={HEALTH_TONES.error} title="The last run could not finish">{HEALTH_LABEL.error}</Tag>;
  else if (q.status === 'unknown') statusTag = <Tag tone={HEALTH_TONES.error} title="Aurora looked and could not tell. Its result says what is missing.">Not sure</Tag>;

  let checked = ago || 'not run yet';
  let checkedLook = 'text-zinc-500';
  // Its own cycle icon, or the one in the header that runs every monitor.
  const notAsked = runError || (q.running ? '' : askError);
  if (notAsked) [checked, checkedLook] = [notAsked, 'text-red-400'];
  else if (q.running) [checked, checkedLook] = ['running now...', 'text-zinc-500'];

  const ask = async () => {
    setAsking(true);
    setRunError('');
    try {
      const res = await fetch(`/api/actions/${encodeURIComponent(q.id)}/run`, { method: 'POST', credentials: 'include' });
      if (res.status === 429) setRunError(NOT_STARTED);
      else if (!res.ok) throw new Error(String(res.status));
      onChanged();
    } catch {
      setRunError('could not run');
    } finally {
      setAsking(false);
    }
  };

  const saveNotify = async (next: NotifyMaker) => {
    setNotifySaving(true);
    setProblem('');
    try {
      const res = await fetch(`/api/actions/${encodeURIComponent(q.id)}`, {
        method: 'PUT',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          // The option alone: the server keeps the saved interval, which may be newer than this row's.
          trigger_config: { notify_maker: next },
        }),
      });
      if (!res.ok) throw new Error(String(res.status));
      const saved = await res.json().catch(() => null);
      setNotifySaved(notifyMakerOf(saved?.action?.trigger_config?.notify_maker));
      onChanged();
    } catch {
      setProblem('Could not save the Slack message setting.');
    } finally {
      setNotifySaving(false);
    }
  };

  const remove = async () => {
    setDeleting(true);
    setProblem('');
    try {
      const res = await fetch(`/api/actions/${encodeURIComponent(q.id)}`, { method: 'DELETE', credentials: 'include' });
      if (!res.ok) throw new Error(String(res.status));
      onChanged();
    } catch {
      setProblem('Could not delete this monitor.');
    } finally {
      setDeleting(false);
      setConfirming(false);
    }
  };

  return (
    <div>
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
            title={q.title}
            snippet={line}
            muted={!live}
          />
          <span className={`${COL.system} truncate text-zinc-500`}>All systems</span>
          <span className={COL.priority}>
            {q.priority ? <PriorityTag priority={q.priority} /> : <span className="text-xs text-zinc-700">—</span>}
          </span>
          {/* One under the other: the column is too narrow for two tags side by side, and neither wraps. */}
          <span className={`${COL.status} flex flex-col items-start gap-1 py-1.5`}>
            {statusTag}
            {q.by_aurora && <Tag tone="zinc" title="Aurora set this up by itself, because nothing was watching it">By Aurora</Tag>}
          </span>
        </button>
        <span className={`${COL.checked} flex items-center justify-end gap-1.5`}>
          <button
            type="button"
            tabIndex={-1}
            onClick={() => setOpen(!open)}
            className={`min-w-0 cursor-pointer truncate text-xs tabular-nums ${checkedLook}`}
            title={runError || `Runs ${askedAgain(q.interval_seconds)}${sooner}`}
          >
            {checked}
          </button>
          {canEdit && live && (
            <button
              type="button"
              onClick={ask}
              disabled={busy}
              aria-label="Run this monitor now"
              title="Run this monitor now"
              className="shrink-0 rounded p-1 text-zinc-500 transition-colors hover:bg-zinc-800/60 hover:text-zinc-200 disabled:cursor-default disabled:hover:bg-transparent disabled:hover:text-zinc-500"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${busy ? 'animate-spin' : ''}`} />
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
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <Field label="What it watches">{q.question}</Field>
            <Field label="Runs">
              {q.enabled ? askedAgain(q.interval_seconds) + sooner : 'paused'} · {q.last_run_at ? `last ran ${ago}` : 'has not run yet'}
            </Field>
            <Field label="Latest result">
              {q.answer ?? 'No result yet'}
              {q.started_by && <span className="block text-zinc-500">{startedBy(q.started_by)}</span>}
              {q.session_id && (
                <>
                  {' '}
                  <Link href={`/chat?sessionId=${encodeURIComponent(q.session_id)}`} className="text-zinc-300 underline underline-offset-2 hover:text-zinc-100">
                    Open the run
                  </Link>
                </>
              )}
            </Field>
            <Field label="Set up by">
              {q.by_aurora ? 'Aurora, by itself: nothing was watching this' : q.maker ?? 'Unknown'}
              {q.by_aurora && q.why && <span className="block text-zinc-500">{q.why}</span>}
            </Field>
            {q.checks.length > 0 && (
              <div className="sm:col-span-2">
                <Field label={`Checks (${q.checks.length})`}>
                  <span className="mb-1.5 block text-zinc-500">
                    Read-only commands Aurora runs every 15 minutes between this monitor&apos;s runs. One that goes off starts a run early.
                  </span>
                  <ul className="flex flex-wrap gap-x-4 gap-y-1.5">
                    {q.checks.map((c) => (
                      <li key={c.name} className="flex items-center gap-1.5">
                        <span className={c.state === 'paused' ? 'text-zinc-500' : ''}>{c.name}</span>
                        {c.state !== 'ok' && (
                          <Tag tone={CHECK_STATES[c.state].tone} title={CHECK_STATES[c.state].title}>{CHECK_STATES[c.state].label}</Tag>
                        )}
                      </li>
                    ))}
                  </ul>
                </Field>
              </div>
            )}
            {!q.by_aurora && <Field label="Slack message to the person who set it up">
              <Select
                value={notify}
                onValueChange={(v) => void saveNotify(v as NotifyMaker)}
                disabled={!canEdit || !live || notifySaving}
              >
                <SelectTrigger className="h-8 w-auto text-sm" aria-label="Slack message to the person who set it up">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {NOTIFY_MAKER_OPTIONS.map((o) => <SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}
                </SelectContent>
              </Select>
              <span className="mt-1 block text-xs text-zinc-500">{notifyMakerHelp(notify, 'them')}</span>
            </Field>}
          </div>

          <div className="flex min-h-9 items-end justify-between gap-3">
            <span />
            {canEdit && live && (
              <div className="flex items-center gap-2">
                {confirming ? (
                  <>
                    <span className="text-xs text-zinc-400">{deleteQuestion(q.parts)}</span>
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

        </div>
      )}
    </div>
  );
}
