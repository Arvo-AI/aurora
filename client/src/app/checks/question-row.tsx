'use client';

import { useState } from 'react';
import Link from 'next/link';
import { ChevronDown, ChevronRight, RefreshCw, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { LIST_ROW, LIST_ROW_HOVER, RowText } from '@/components/ui/list';
import { PriorityTag, Tag } from '@/components/ui/tag';
import { COL, Field, HEALTH_TONES, PRIORITY_LABEL, type Health } from './row';
import type { Question } from './types';

/** The health a question counts as in the Status filter and in sorting. Asking is not a filter choice. */
export function questionHealth(q: Question): Health {
  if (q.status === 'problem') return 'firing';
  if (q.status === 'ok') return q.stale ? 'stale' : 'ok';
  if (q.status === 'unknown') return 'error';
  return 'pending';
}

/** What a row says when it was asked and no look started. */
export const NOT_STARTED = 'Not started. It is already being looked into, or too many runs were started just now.';

/** What a row says when every question was asked at once and this one's asker has left. */
export const ASKER_LEFT = 'Not asked. The person who asked this left: ask it from its own row.';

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
  /** Why the header's ask-everything did not start this one, or ''. */
  readonly askError?: string;
  readonly onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [details, setDetails] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [asking, setAsking] = useState(false);
  const [problem, setProblem] = useState('');
  const [runError, setRunError] = useState('');

  const health = questionHealth(q);
  const busy = q.running || asking;
  const live = q.state !== 'retired';
  const ago = q.last_run_at ? formatTimeAgo(q.last_run_at) : '';
  const Chevron = open ? ChevronDown : ChevronRight;
  const DetailsChevron = details ? ChevronDown : ChevronRight;

  let line = 'Not answered yet';
  if (q.running) line = 'Aurora is looking into this...';
  else if (q.answer) line = q.answer;

  let statusTag = <Tag tone="zinc" title="Not answered yet">Pending</Tag>;
  if (q.running) statusTag = <Tag tone="blue" dot pulse title="Aurora is looking into this now">Asking</Tag>;
  else if (health === 'firing') statusTag = <Tag tone={HEALTH_TONES.firing} title="The last answer found a problem">Problem</Tag>;
  else if (health === 'stale') statusTag = <Tag tone={HEALTH_TONES.stale} title="It has not been answered when it should have been, so the last answer may no longer be true">Stale</Tag>;
  else if (health === 'ok') statusTag = <Tag tone={HEALTH_TONES.ok} title="The last answer found no problem">OK</Tag>;
  else if (health === 'error') statusTag = <Tag tone={HEALTH_TONES.error} title="Aurora looked and could not tell. Its answer says what is missing.">Not sure</Tag>;
  if (q.asker_left && !q.running) statusTag = <Tag tone={HEALTH_TONES.stale} title="The person who asked this is no longer in the organization, so it is not asked on schedule">Not scheduled</Tag>;

  let checked = ago || 'not asked yet';
  let checkedLook = health === 'stale' ? 'text-orange-400' : 'text-zinc-500';
  // Its own cycle icon, or the one in the header that asks every question.
  // What the header's icon said about an asker who left is over once someone has taken the question over.
  const stillTrue = askError === ASKER_LEFT && !q.asker_left ? '' : askError;
  const notAsked = runError || (q.running ? '' : stillTrue);
  const schedule = q.asker_left ? 'Not asked on schedule: the person who asked it left' : `Asked ${askedAgain(q.interval_seconds)}`;
  if (notAsked) [checked, checkedLook] = [notAsked, 'text-red-400'];
  else if (q.running) [checked, checkedLook] = ['asking now...', 'text-zinc-500'];

  const ask = async () => {
    setAsking(true);
    setRunError('');
    try {
      const res = await fetch('/api/detection/questions/run', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        // Asked from its own row: one whose asker left becomes this person's.
        body: JSON.stringify({ ids: [q.id], take_over: true }),
      });
      if (!res.ok) throw new Error(String(res.status));
      const queued: unknown = (await res.json().catch(() => null))?.queued;
      if (Array.isArray(queued) && !queued.includes(q.id)) {
        setRunError(NOT_STARTED);
      }
      onChanged();
    } catch {
      setRunError('could not ask');
    } finally {
      setAsking(false);
    }
  };

  const remove = async () => {
    setDeleting(true);
    setProblem('');
    try {
      const res = await fetch(`/api/detection/questions/${encodeURIComponent(q.id)}/retire`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason: 'Deleted from the Monitoring page.' }),
      });
      if (!res.ok) throw new Error(String(res.status));
      onChanged();
    } catch {
      setProblem('Could not delete this question.');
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
            title={<>{q.title}<Tag tone="zinc" className="ml-2 align-middle" title="Aurora answers this in words instead of reading a number">Question</Tag></>}
            snippet={line}
            muted={!live}
          />
          <span className={`${COL.system} truncate text-zinc-500`}>All systems</span>
          <span className={COL.priority}>
            {q.priority ? <PriorityTag priority={q.priority} /> : <span className="text-xs text-zinc-700">—</span>}
          </span>
          <span className={COL.status}>{statusTag}</span>
        </button>
        <span className={`${COL.checked} flex items-center justify-end gap-1.5`}>
          <button
            type="button"
            tabIndex={-1}
            onClick={() => setOpen(!open)}
            className={`min-w-0 cursor-pointer truncate text-xs tabular-nums ${checkedLook}`}
            title={notAsked || schedule}
          >
            {checked}
          </button>
          {canEdit && live && (
            <button
              type="button"
              onClick={ask}
              disabled={busy}
              aria-label="Ask this question now"
              title="Ask this question now"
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
          {q.asker_left && (
            <p className="text-xs text-orange-400">
              The person who asked this is no longer in the organization, so it is not asked on schedule.{' '}
              {canEdit ? 'Ask it now to restart it.' : 'Someone who can edit monitors can ask it again to restart it.'}
            </p>
          )}
          {health === 'stale' && !q.asker_left && (
            <p className="text-xs text-orange-400">
              Stale. It should be asked {askedAgain(q.interval_seconds)} and was last answered {ago}. The answer may no longer be true.
            </p>
          )}
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <Field label="The question">{q.question}</Field>
            <Field label="Aurora's answer">{q.answer ?? 'Not answered yet'}</Field>
            {q.evidence !== null && <Field label="What it looked at">{q.evidence}</Field>}
            <Field label="Asked again">
              {q.asker_left ? 'not on schedule' : askedAgain(q.interval_seconds)} · {q.last_run_at ? `last answered ${ago}` : 'not answered yet'}
            </Field>
            <Field label="Priority">{q.priority ? PRIORITY_LABEL[q.priority] : 'Not set yet'}</Field>
            {q.status === 'problem' && q.problem_since && (
              <Field label="Problem since">{formatTimeAgo(q.problem_since)}</Field>
            )}
            {q.status === 'problem' && q.incident_id && (
              <Field label="Incident">
                <Link href={`/incidents/${encodeURIComponent(q.incident_id)}`} className="text-zinc-300 underline underline-offset-2 hover:text-zinc-100">
                  Open the incident
                </Link>
              </Field>
            )}
          </div>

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
                    <span className="text-xs text-zinc-400">Delete this question? Aurora stops asking it.</span>
                    <Button variant="destructive" size="sm" disabled={deleting} onClick={remove}>
                      {deleting ? 'Deleting...' : 'Delete question'}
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
                      aria-label="Delete this question" title="Delete this question"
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
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <Field label="Record">{q.run_count} {q.run_count === 1 ? 'investigation' : 'investigations'}</Field>
              <Field label="Added">{formatTimeAgo(q.created_at)}</Field>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
