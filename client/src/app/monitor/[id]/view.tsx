'use client';

import { useEffect, useRef, useState, type ComponentType, type ReactNode } from 'react';
import Link from 'next/link';
import {
  AlertCircle, AlertTriangle, CheckCircle2, ChevronDown, ChevronRight, ChevronUp, Clock, HelpCircle, Radar, Server,
} from 'lucide-react';
import { useQuery } from '@/lib/query';
import { PriorityTag, Tag } from '@/components/ui/tag';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { every, formatNumber, runValue } from '../plain';
import { QuestionAbout, askedAgain, askedWords, questionHealth, useAsk } from '../question-row';
import {
  CheckAbout, CycleButton, HEALTH_LABEL, HEALTH_TONES, checkedWords, headline, healthOf, type Health, type RunState,
} from '../row';
import type { Check, CheckFire, CheckHistory, CheckRun, Question, QuestionHistory, QuestionRun } from '../types';

// A monitor, or a question, laid out the way an incident's page is: who it is and
// where it stands at the top, then one section after another under a rule. The
// sections are about its runs: the last one in full, the earlier ones, and the
// problems they found.

async function fetchJson<T>(key: string, signal: AbortSignal): Promise<T> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load history: ${res.status}`);
  return res.json();
}

/** Reads a history, and reads it again when *stamp* changes: a new run has come in. */
function useHistory<T>(key: string, stamp: string) {
  const { data, error, mutate } = useQuery<T>(key, fetchJson, { staleTime: 5_000, retryCount: 1 });
  const seen = useRef(stamp);
  useEffect(() => {
    if (seen.current === stamp) return;
    seen.current = stamp;
    void mutate();
  }, [stamp, mutate]);
  return { history: data, failed: Boolean(error) && !data };
}

// ---- the pieces every section is made of, in the incident page's shapes ----

type PillLook = Health | 'running';

const PILL: Record<PillLook, { box: string; text: string; Icon: ComponentType<{ className?: string }> | null }> = {
  ok: { box: 'bg-green-500/10 border-green-500/30', text: 'text-green-400', Icon: CheckCircle2 },
  problem: { box: 'bg-red-500/10 border-red-500/30', text: 'text-red-400', Icon: AlertCircle },
  error: { box: 'bg-amber-500/10 border-amber-500/30', text: 'text-amber-400', Icon: AlertTriangle },
  stale: { box: 'bg-orange-500/10 border-orange-500/30', text: 'text-orange-400', Icon: Clock },
  pending: { box: 'bg-zinc-500/10 border-zinc-500/30', text: 'text-zinc-300', Icon: Clock },
  paused: { box: 'bg-sky-500/10 border-sky-500/30', text: 'text-sky-400', Icon: Clock },
  retired: { box: 'bg-zinc-500/10 border-zinc-500/30', text: 'text-zinc-400', Icon: Clock },
  // No icon: a dot that pulses while it is running.
  running: { box: 'bg-blue-500/10 border-blue-500/30', text: 'text-blue-400', Icon: null },
};

function StatusPill({ look, children }: { readonly look: PillLook; readonly children: ReactNode }) {
  const { box, text, Icon } = PILL[look];
  return (
    <div className={`flex items-center gap-2 px-3 py-1.5 rounded-full border ${box}`}>
      {Icon ? <Icon className={`w-3.5 h-3.5 ${text}`} /> : (
        <span className="relative flex h-2.5 w-2.5">
          <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-blue-400 opacity-75" />
          <span className="relative inline-flex rounded-full h-2.5 w-2.5 bg-blue-500" />
        </span>
      )}
      <span className={`text-xs font-semibold ${text}`}>{children}</span>
    </div>
  );
}

function Rule() {
  return <div className="border-t border-zinc-800" />;
}

function Section({ title, children }: { readonly title: string; readonly children: ReactNode }) {
  return (
    <div>
      <h2 className="text-lg font-medium text-zinc-50 mb-4">{title}</h2>
      {children}
    </div>
  );
}

function Stat({ label, title, children }: { readonly label: string; readonly title?: string; readonly children: ReactNode }) {
  return (
    <div className="min-w-0">
      <p className="text-[11px] text-zinc-500 uppercase tracking-wider">{label}</p>
      <div className="text-sm text-zinc-200 mt-0.5 break-words" title={title}>{children}</div>
    </div>
  );
}

function Stats({ children }: { readonly children: ReactNode }) {
  return (
    <div className="rounded-lg bg-zinc-900/50 border border-zinc-800 p-4 mt-4">
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">{children}</div>
    </div>
  );
}

/** A block of text as it was written: a command, what it printed, an error. */
function Printed({ label, prose = false, children }: {
  readonly label: string;
  /** Sentences, not output: no fixed-width type. */
  readonly prose?: boolean;
  readonly children: string;
}) {
  return (
    <div className="mt-4">
      <p className="text-[11px] text-zinc-500 uppercase tracking-wider mb-2">{label}</p>
      <div className="p-4 rounded-lg bg-zinc-900 border border-zinc-800">
        <pre className={`whitespace-pre-wrap break-words text-zinc-400 ${prose ? 'font-sans text-sm' : 'font-mono text-xs'}`}>{children}</pre>
      </div>
    </div>
  );
}

function Quiet({ children }: { readonly children: ReactNode }) {
  return <p className="text-sm text-zinc-500">{children}</p>;
}

function HistoryState({ loaded, failed, what }: { readonly loaded: boolean; readonly failed: boolean; readonly what: string }) {
  if (loaded) return null;
  return failed ? <p className="text-sm text-red-400">Could not load {what}.</p> : <Quiet>Loading...</Quiet>;
}

/** The time a thing happened: how long ago, and the full date on hover. */
function fullTime(at: string): string {
  return new Date(at).toLocaleString();
}

/** A row that opens to say more. */
function OpeningRow({ open, onToggle, children, more }: {
  readonly open: boolean;
  readonly onToggle: () => void;
  readonly children: ReactNode;
  readonly more: ReactNode;
}) {
  return (
    <div>
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        className="flex w-full items-center gap-3 px-3 py-2 rounded-md text-sm text-left hover:bg-zinc-800/50 transition-colors"
      >
        {children}
        <ChevronRight className={`w-4 h-4 shrink-0 text-zinc-500 transition-transform ${open ? 'rotate-90' : ''}`} />
      </button>
      {open && <div className="px-3 pb-4 pt-2">{more}</div>}
    </div>
  );
}

function Rows({ children }: { readonly children: ReactNode }) {
  return <div className="rounded-lg border border-zinc-800 bg-zinc-900/20 p-3 space-y-1">{children}</div>;
}

function IncidentLink({ id, children }: { readonly id: string; readonly children: ReactNode }) {
  return (
    <Link href={`/incidents/${encodeURIComponent(id)}`} className="inline-flex items-center gap-1 text-blue-400 hover:text-blue-300">
      {children}
      <ChevronRight className="w-3.5 h-3.5" />
    </Link>
  );
}

// ---- a monitor that reads a number or a text ----

const RUN_HEALTH: Record<CheckRun['status'], Health> = { pass: 'ok', fail: 'problem', error: 'error' };
const RUN_TEXT: Record<CheckRun['status'], string> = { pass: 'text-green-400', fail: 'text-red-400', error: 'text-amber-400' };
const RUN_SAYS: Record<CheckRun['status'], string> = {
  pass: 'The run was healthy.',
  fail: 'The run found the problem this monitor looks for.',
  error: 'The monitor could not run or could not read its output, so this run says nothing about the system.',
};

function took(run: CheckRun): string {
  return run.duration_ms === null ? '—' : formatNumber(run.duration_ms, 'milliseconds');
}

/** One run in full: what it found, how long it took, why it failed, and what the command printed. */
function RunDetail({ check, run }: { readonly check: Check; readonly run: CheckRun }) {
  const value = runValue(check, run, run.revision === check.revision);
  return (
    <>
      <p className="text-sm text-zinc-300">{RUN_SAYS[run.status]}</p>
      <Stats>
        <Stat label="Result"><span className={RUN_TEXT[run.status]}>{HEALTH_LABEL[RUN_HEALTH[run.status]]}</span></Stat>
        <Stat label="Value">{value ?? '—'}</Stat>
        <Stat label="Took">{took(run)}</Stat>
        <Stat label="When" title={fullTime(run.at)}>{formatTimeAgo(run.at)}</Stat>
      </Stats>
      {run.detail && <Printed label={run.status === 'error' ? 'What went wrong' : 'Why'}>{run.detail}</Printed>}
      {run.observed && <Printed label="Output, as printed">{run.observed}</Printed>}
      {run.observed === undefined && (
        <p className="mt-3 text-xs text-zinc-600">What the command printed, and why a run failed, are shown to editors only.</p>
      )}
      {run.revision !== check.revision && (
        <p className="mt-3 text-xs text-zinc-600">This was a run of an earlier version of the monitor (revision {run.revision}).</p>
      )}
    </>
  );
}

function RunRow({ check, run, open, onToggle }: {
  readonly check: Check;
  readonly run: CheckRun;
  readonly open: boolean;
  readonly onToggle: () => void;
}) {
  const health = RUN_HEALTH[run.status];
  const value = runValue(check, run, run.revision === check.revision);
  // A run that could not run has no value: its line is the reason.
  const said = [value, run.detail].filter(Boolean).join(' · ');
  return (
    <OpeningRow open={open} onToggle={onToggle} more={<RunDetail check={check} run={run} />}>
      <span className="w-20 shrink-0 text-xs text-zinc-500" title={fullTime(run.at)}>{formatTimeAgo(run.at)}</span>
      <span className="w-28 shrink-0"><Tag tone={HEALTH_TONES[health]}>{HEALTH_LABEL[health]}</Tag></span>
      <span className="flex-1 min-w-0 truncate text-zinc-300">{said || '—'}</span>
      <span className="shrink-0 text-xs tabular-nums text-zinc-500">{took(run)}</span>
    </OpeningRow>
  );
}

const OUTCOME_WORDS: Record<string, string> = { hit: 'Real problem', false: 'False alarm' };

function FireRow({ check, fire }: { readonly check: Check; readonly fire: CheckFire }) {
  // Shown as printed: the monitor may have been a different version when this happened.
  const value = fire.observed === undefined
    ? null
    : runValue(check, { status: 'fail', observed: fire.observed, at: fire.fired_at }, false);
  return (
    <div className="flex items-center gap-3 px-3 py-2 rounded-md text-sm">
      <span className="w-20 shrink-0 text-xs text-zinc-500" title={fullTime(fire.fired_at)}>{formatTimeAgo(fire.fired_at)}</span>
      <span className="flex-1 min-w-0 truncate text-zinc-300">{value ?? 'Problem found'}</span>
      <span className="shrink-0 text-xs text-zinc-500" title={fire.cleared_at ? fullTime(fire.cleared_at) : undefined}>
        {fire.cleared_at ? `cleared ${formatTimeAgo(fire.cleared_at)}` : 'not cleared'}
      </span>
      <span className="w-24 shrink-0 text-xs text-zinc-500">{OUTCOME_WORDS[fire.outcome ?? ''] ?? 'Not graded'}</span>
      <span className="w-36 shrink-0 text-right text-xs">
        {fire.incident_id ? (
          <IncidentLink id={fire.incident_id}>{fire.opened_incident ? 'Opened an incident' : 'Joined an incident'}</IncidentLink>
        ) : <span className="text-zinc-600">No incident</span>}
      </span>
    </div>
  );
}

export function CheckView({ check, canEdit, runState, runError, onRun, onChanged, onDeleted }: {
  readonly check: Check;
  readonly canEdit: boolean;
  readonly runState: RunState;
  /** Why the run this person asked for could not start, or ''. */
  readonly runError: string;
  readonly onRun: () => void;
  readonly onChanged: () => void;
  readonly onDeleted: () => void;
}) {
  const [showCommand, setShowCommand] = useState(false);
  const [opened, setOpened] = useState<string | null>(null);
  const { history, failed } = useHistory<CheckHistory>(
    `/api/detection/checks/${encodeURIComponent(check.id)}/history`, `${check.run_count}|${check.last_run_at}`,
  );

  const health = healthOf(check);
  const running = runState === 'running';
  const { title } = headline(check);
  const [checked, checkedLook] = checkedWords(check, runState, runError);
  const [latest, ...earlier] = history?.runs ?? [];
  const fires = history?.fires ?? [];

  return (
    <div className="space-y-8">
      <div>
        {/* Top row: priority and what this is on the left, where it stands on the right. */}
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-4">
            {check.priority && <PriorityTag priority={check.priority} size="md" />}
            <span className="inline-flex items-center gap-1.5 text-zinc-400">
              <Radar className="w-5 h-5" />
              Monitor
            </span>
          </div>
          <div className="flex items-center gap-3">
            <StatusPill look={running ? 'running' : health}>{running ? 'Running now...' : HEALTH_LABEL[health]}</StatusPill>
          </div>
        </div>

        <h1 className="text-lg font-semibold text-zinc-50 mb-3">{title}</h1>

        <div className="flex items-center text-sm text-zinc-500">
          <div className="flex flex-wrap items-center gap-4">
            <div className="flex items-center gap-1.5">
              <Server className="w-4 h-4" />
              <span className="text-zinc-300">{check.asset}</span>
            </div>
            <div className="flex items-center gap-1.5">
              <Clock className="w-4 h-4" />
              <span className={checkedLook === 'text-zinc-500' ? '' : checkedLook}>{checked}</span>
              {canEdit && check.state !== 'retired' && (
                <CycleButton
                  label="Run this monitor now"
                  title={check.paused_reason ? 'Paused. Resume it first.' : 'Run this monitor now'}
                  disabled={running || Boolean(check.paused_reason)}
                  spinning={running}
                  onClick={onRun}
                />
              )}
            </div>
            <span className="text-zinc-700">•</span>
            <span>Runs {every(check.interval_seconds)}</span>
            <button
              type="button"
              onClick={() => setShowCommand(!showCommand)}
              className="inline-flex items-center text-zinc-500 hover:text-zinc-300 transition-colors"
              aria-label={showCommand ? 'Hide the command' : 'Show the command'}
              aria-expanded={showCommand}
            >
              {showCommand ? <ChevronUp className="w-4 h-4 mr-1" /> : <ChevronDown className="w-4 h-4 mr-1" />}
              Command
            </button>
          </div>
        </div>

        {showCommand && (
          <div className="mt-3 p-4 rounded-lg bg-zinc-900 border border-zinc-800">
            <pre className="text-xs font-mono text-zinc-400 whitespace-pre-wrap break-all">{check.command}</pre>
          </div>
        )}
      </div>

      <Rule />

      <Section title="Last run">
        <HistoryState loaded={Boolean(history)} failed={failed} what="this monitor's runs" />
        {history && !latest && <Quiet>This monitor has not run yet.</Quiet>}
        {latest && <RunDetail check={check} run={latest} />}
      </Section>

      <Rule />

      <Section title="Earlier runs">
        <HistoryState loaded={Boolean(history)} failed={failed} what="this monitor's runs" />
        {history && earlier.length === 0 && <Quiet>No earlier runs are recorded.</Quiet>}
        {earlier.length > 0 && (
          <Rows>
            {earlier.map((run) => (
              <RunRow
                key={run.at} check={check} run={run}
                open={opened === run.at} onToggle={() => setOpened(opened === run.at ? null : run.at)}
              />
            ))}
          </Rows>
        )}
      </Section>

      <Rule />

      <Section title="Problems found">
        <p className="-mt-2 mb-4 text-sm text-zinc-500">
          A problem starts with the first run that fails and is cleared by the first run that passes again.
        </p>
        <HistoryState loaded={Boolean(history)} failed={failed} what="this monitor's problems" />
        {history && fires.length === 0 && <Quiet>No problem is recorded for this monitor.</Quiet>}
        {fires.length > 0 && (
          <Rows>
            {fires.map((fire) => <FireRow key={fire.fired_at} check={check} fire={fire} />)}
          </Rows>
        )}
      </Section>

      <Rule />

      <Section title="About this monitor">
        <CheckAbout check={check} canEdit={canEdit} onChanged={onChanged} onDeleted={onDeleted} />
      </Section>
    </div>
  );
}

// ---- a question Aurora answers by looking ----

const ANSWER_HEALTH: Record<QuestionRun['status'], Health> = { ok: 'ok', problem: 'problem', unknown: 'error' };
const ANSWER_TEXT: Record<QuestionRun['status'], string> = { ok: 'text-green-400', problem: 'text-red-400', unknown: 'text-amber-400' };
// A question that could not be answered says "Not sure" where a monitor says "Monitor failed".
const ANSWER_LABEL: Record<QuestionRun['status'], string> = { ok: 'OK', problem: 'Problem', unknown: 'Not sure' };

function AnswerDetail({ run }: { readonly run: QuestionRun }) {
  return (
    <>
      <div className="prose dark:prose-invert prose-sm max-w-none">
        <p className="whitespace-pre-wrap">{run.answer || 'Aurora looked into this and gave no answer.'}</p>
      </div>
      <Stats>
        <Stat label="Result"><span className={ANSWER_TEXT[run.status]}>{ANSWER_LABEL[run.status]}</span></Stat>
        <Stat label="Answered" title={fullTime(run.at)}>{formatTimeAgo(run.at)}</Stat>
        <Stat label="Incident">
          {run.incident_id ? <IncidentLink id={run.incident_id}>Open the incident</IncidentLink> : 'None'}
        </Stat>
      </Stats>
      {run.evidence && <Printed label="What it looked at" prose>{run.evidence}</Printed>}
    </>
  );
}

export function QuestionView({ question: q, canEdit, onChanged, onDeleted }: {
  readonly question: Question;
  readonly canEdit: boolean;
  readonly onChanged: () => void;
  readonly onDeleted: () => void;
}) {
  const [opened, setOpened] = useState<string | null>(null);
  const { asking, runError, ask } = useAsk(q, onChanged);
  const { history, failed } = useHistory<QuestionHistory>(
    `/api/detection/questions/${encodeURIComponent(q.id)}/history`, `${q.run_count}|${q.last_run_at}`,
  );

  const health = questionHealth(q);
  const busy = q.running || asking;
  const [checked, checkedLook] = askedWords(q, runError);
  const [latest, ...earlier] = history?.runs ?? [];
  // A question that could not be answered is "Not sure", as on its row.
  const standing = health === 'error' ? 'Not sure' : HEALTH_LABEL[health];

  return (
    <div className="space-y-8">
      <div>
        <div className="flex items-center justify-between mb-4">
          <div className="flex items-center gap-4">
            {q.priority && <PriorityTag priority={q.priority} size="md" />}
            <span className="inline-flex items-center gap-1.5 text-zinc-400" title="Aurora answers this in words instead of reading a number">
              <HelpCircle className="w-5 h-5" />
              Question
            </span>
          </div>
          <div className="flex items-center gap-3">
            <StatusPill look={q.running ? 'running' : health}>{q.running ? 'Aurora is looking into this...' : standing}</StatusPill>
          </div>
        </div>

        <h1 className="text-lg font-semibold text-zinc-50 mb-3">{q.title}</h1>

        <div className="flex items-center text-sm text-zinc-500">
          <div className="flex flex-wrap items-center gap-4">
            <div className="flex items-center gap-1.5">
              <Server className="w-4 h-4" />
              <span className="text-zinc-300">All systems</span>
            </div>
            <div className="flex items-center gap-1.5">
              <Clock className="w-4 h-4" />
              <span className={checkedLook === 'text-zinc-500' ? '' : checkedLook}>{checked}</span>
              {canEdit && q.state !== 'retired' && (
                <CycleButton label="Ask this question now" disabled={busy} spinning={busy} onClick={ask} />
              )}
            </div>
            <span className="text-zinc-700">•</span>
            <span>Asked {askedAgain(q.interval_seconds)}</span>
          </div>
        </div>
      </div>

      <Rule />

      <Section title="Aurora's answer">
        <HistoryState loaded={Boolean(history)} failed={failed} what="this question's answers" />
        {history && !latest && <Quiet>Not answered yet.</Quiet>}
        {latest && <AnswerDetail run={latest} />}
      </Section>

      <Rule />

      <Section title="Earlier answers">
        <HistoryState loaded={Boolean(history)} failed={failed} what="this question's answers" />
        {history && earlier.length === 0 && <Quiet>No earlier answers are recorded.</Quiet>}
        {earlier.length > 0 && (
          <Rows>
            {earlier.map((run) => (
              <OpeningRow
                key={run.at} open={opened === run.at} onToggle={() => setOpened(opened === run.at ? null : run.at)}
                more={<AnswerDetail run={run} />}
              >
                <span className="w-20 shrink-0 text-xs text-zinc-500" title={fullTime(run.at)}>{formatTimeAgo(run.at)}</span>
                <span className="w-28 shrink-0"><Tag tone={HEALTH_TONES[ANSWER_HEALTH[run.status]]}>{ANSWER_LABEL[run.status]}</Tag></span>
                <span className="flex-1 min-w-0 truncate text-zinc-300">{run.answer || '—'}</span>
              </OpeningRow>
            ))}
          </Rows>
        )}
      </Section>

      <Rule />

      <Section title="About this question">
        <QuestionAbout question={q} canEdit={canEdit} onDeleted={onDeleted} />
      </Section>
    </div>
  );
}
