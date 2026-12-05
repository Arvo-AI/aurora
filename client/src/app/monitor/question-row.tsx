'use client';

import { useState } from 'react';
import Link from 'next/link';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { LIST_ROW, LIST_ROW_HOVER, RowText } from '@/components/ui/list';
import { PriorityTag, Tag } from '@/components/ui/tag';
import { COL, CycleButton, EndButtons, Field, HEALTH_TONES, OpenPageLink, PRIORITY_LABEL, STANDING_LOOK, type Health } from './row';
import type { Question } from './types';

/** The health a question counts as in the Status filter and in sorting. Asking is not a filter choice. */
export function questionHealth(q: Question): Health {
  if (q.status === 'problem') return 'problem';
  if (q.status === 'ok') return q.stale ? 'stale' : 'ok';
  if (q.status === 'unknown') return 'error';
  return 'pending';
}

/** What a row says when it was asked and no look started. */
export const NOT_STARTED = 'Not started. It is already being looked into, or too many runs were started just now.';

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

/** The line under a question's title: its last answer, or that it has none yet. */
export function answerLine(q: Question): string {
  if (q.running) return 'Aurora is looking into this...';
  return q.answer ?? 'Not answered yet';
}

/** A question's status, in the tag its row shows. */
export function QuestionStatus({ question: q }: { readonly question: Question }) {
  const health = questionHealth(q);
  if (q.running) return <Tag tone="blue" dot pulse title="Aurora is looking into this now">Asking</Tag>;
  if (health === 'problem') return <Tag tone={HEALTH_TONES.problem} title="The last answer found a problem">Problem</Tag>;
  if (health === 'stale') return <Tag tone={HEALTH_TONES.stale} title="It has not been answered when it should have been, so the last answer may no longer be true">Stale</Tag>;
  if (health === 'ok') return <Tag tone={HEALTH_TONES.ok} title="The last answer found no problem">OK</Tag>;
  if (health === 'error') return <Tag tone={HEALTH_TONES.error} title="Aurora looked and could not tell. Its answer says what is missing.">Not sure</Tag>;
  return <Tag tone="zinc" title="Not answered yet">Pending</Tag>;
}

/** Asking one question now, from its row or from its own page. */
export function useAsk(q: Question, onChanged: () => void) {
  const [asking, setAsking] = useState(false);
  const [runError, setRunError] = useState('');
  const ask = async () => {
    setAsking(true);
    setRunError('');
    try {
      const res = await fetch('/api/detection/questions/run', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: [q.id] }),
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
  return { asking, runError, ask };
}

/** When a question was last answered, in words, and the colour they take. An ask that did not start speaks first. */
export function askedWords(q: Question, notAsked: string): readonly [string, string] {
  if (notAsked) return [notAsked, 'text-red-400'];
  if (q.running) return ['asking now...', 'text-zinc-500'];
  const ago = q.last_run_at ? formatTimeAgo(q.last_run_at) : '';
  return [ago || 'not asked yet', questionHealth(q) === 'stale' ? 'text-orange-400' : 'text-zinc-500'];
}

/** Whether all is well, in a sentence: what an open row says under Status. The answer is Aurora's own. */
function standing(q: Question): { head: string; rest: string } {
  if (q.running) return { head: 'Aurora is looking into this now.', rest: '' };
  const answer = q.answer ?? '';
  switch (questionHealth(q)) {
    case 'ok': return { head: 'Everything is good.', rest: answer };
    case 'problem': return { head: 'It found a problem.', rest: answer };
    case 'error': return { head: 'Aurora could not tell.', rest: answer };
    case 'stale': return {
      head: 'Out of date.',
      rest: `It should be asked ${askedAgain(q.interval_seconds)} and was last answered ${q.last_run_at ? formatTimeAgo(q.last_run_at) : 'never'}.${answer ? ` The last answer: ${answer}` : ''}`,
    };
    default: return { head: 'Not answered yet.', rest: '' };
  }
}

/**
 * What an open row says, and no more: what the question watches, and whether all is
 * well. Everything else about it is on its own page.
 */
export function QuestionSummary({ question: q, canEdit, onChanged }: {
  readonly question: Question;
  readonly canEdit: boolean;
  readonly onChanged: () => void;
}) {
  const { head, rest } = standing(q);
  return (
    <div className="space-y-4 border-t border-zinc-800/60 px-2 pb-5 pt-4">
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <Field label="What it watches">{q.question}</Field>
        <Field label="Status">
          <span className={q.running ? 'text-blue-400' : STANDING_LOOK[questionHealth(q)]}>{head}</span>{rest ? ` ${rest}` : ''}
          {q.status === 'problem' && q.incident_id && (
            <>
              {' '}
              <Link href={`/incidents/${encodeURIComponent(q.incident_id)}`} className="text-zinc-300 underline underline-offset-2 hover:text-zinc-100">
                Open the incident
              </Link>
            </>
          )}
        </Field>
      </div>
      <div className="flex justify-end">
        <EndButtons
          what="question" retireUrl={`/api/detection/questions/${encodeURIComponent(q.id)}/retire`}
          canDelete={canEdit && q.state !== 'retired'} onDeleted={onChanged}
        >
          <OpenPageLink id={q.id} what="question" />
        </EndButtons>
      </div>
    </div>
  );
}

/**
 * Everything else a question says about itself, for its own page. The page shows the
 * answer, what Aurora looked at and the incident itself, so they are not repeated here.
 */
export function QuestionAbout({ question: q, canEdit, onDeleted }: {
  readonly question: Question;
  readonly canEdit: boolean;
  readonly onDeleted: () => void;
}) {
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <Field label="What it watches">{q.question}</Field>
        <Field label="Asked again">
          {askedAgain(q.interval_seconds)} · {q.last_run_at ? `last answered ${formatTimeAgo(q.last_run_at)}` : 'not answered yet'}
        </Field>
        <Field label="Priority">{q.priority ? PRIORITY_LABEL[q.priority] : 'Not set yet'}</Field>
        {q.status === 'problem' && q.problem_since && (
          <Field label="Problem since">{formatTimeAgo(q.problem_since)}</Field>
        )}
        <Field label="Record">{q.run_count} {q.run_count === 1 ? 'investigation' : 'investigations'}</Field>
        <Field label="Added">{formatTimeAgo(q.created_at)}</Field>
      </div>
      {canEdit && q.state !== 'retired' && (
        <div className="flex justify-end">
          <EndButtons
            what="question" retireUrl={`/api/detection/questions/${encodeURIComponent(q.id)}/retire`}
            canDelete onDeleted={onDeleted}
          />
        </div>
      )}
    </div>
  );
}

export function QuestionRow({ question: q, canEdit, askError = '', onChanged }: {
  readonly question: Question;
  readonly canEdit: boolean;
  /** Why the header's ask-everything did not start this one, or ''. */
  readonly askError?: string;
  readonly onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const { asking, runError, ask } = useAsk(q, onChanged);

  const busy = q.running || asking;
  const live = q.state !== 'retired';
  const Chevron = open ? ChevronDown : ChevronRight;
  // Its own cycle icon, or the one in the header that asks every question.
  const notAsked = runError || (q.running ? '' : askError);
  const [checked, checkedLook] = askedWords(q, notAsked);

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
            snippet={answerLine(q)}
            muted={!live}
          />
          <span className={`${COL.system} truncate text-zinc-500`}>All systems</span>
          <span className={COL.priority}>
            {q.priority ? <PriorityTag priority={q.priority} /> : <span className="text-xs text-zinc-700">—</span>}
          </span>
          <span className={COL.status}><QuestionStatus question={q} /></span>
        </button>
        <span className={`${COL.checked} flex items-center justify-end gap-1.5`}>
          <button
            type="button"
            tabIndex={-1}
            onClick={() => setOpen(!open)}
            className={`min-w-0 cursor-pointer truncate text-xs tabular-nums ${checkedLook}`}
            title={runError || `Asked ${askedAgain(q.interval_seconds)}`}
          >
            {checked}
          </button>
          {canEdit && live && (
            <CycleButton label="Ask this question now" disabled={busy} spinning={busy} onClick={ask} />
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

      {open && <QuestionSummary question={q} canEdit={canEdit} onChanged={onChanged} />}
    </div>
  );
}
