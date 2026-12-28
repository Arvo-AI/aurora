'use client';

import { useEffect, useState } from 'react';
import { notFound } from 'next/navigation';
import { Plus, Radar, RefreshCw, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useQuery } from '@/lib/query';
import { FilterBar, HeaderButton, PageHeader, PageShell } from '@/components/page/PageShell';
import { FilterPills, List, ListHeader, ListSearch, LIST_ROW, RowText, SortHeader, SURFACE } from '@/components/ui/list';
import { sortRows, useTableSort } from '@/hooks/useTableSort';
import { useUrlParam } from '@/hooks/useUrlParam';
import { useMonitoringVersion } from '@/hooks/useDetectionEnabled';
import { Tag } from '@/components/ui/tag';
import MonitorsPage from './actions/monitors-page';
import { CreateMonitorDialog } from './create-monitor';
import { ASKER_LEFT, NOT_STARTED, QuestionRow, questionHealth } from './question-row';
import { CheckRow, COL, HEALTH_LABEL, HEALTH_RANK, healthOf, PRIORITY_LABEL, PRIORITY_RANK, type Health, type RunState } from './row';
import { PRIORITIES, type Check, type ChecksResponse, type MonitorRequest, type Question } from './types';

// The code and the API call a monitor a "check". The page says "monitor".
const CHECKS_KEY = '/api/detection/checks';
const ACTIONS_KEY = '/api/actions';

async function checksFetcher(key: string, signal: AbortSignal): Promise<ChecksResponse> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load monitors: ${res.status}`);
  const data = await res.json();
  return {
    enabled: data.enabled !== false,
    checks: data.checks || [],
    questions: data.questions || [],
    can_edit: Boolean(data.can_edit),
    describing: Boolean(data.describing),
    requests: data.requests || [],
  };
}

// Stores the same shape the Actions page stores under this key (the cache is keyed by URL).
async function actionsFetcher(key: string, signal: AbortSignal): Promise<unknown[]> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load actions: ${res.status}`);
  const data = await res.json();
  return data.actions || [];
}

// The status filter: every state a listed monitor can be in.
const STATUS_FILTERS = ['all', 'firing', 'error', 'stale', 'ok', 'paused', 'pending'] as const;
type StatusFilter = typeof STATUS_FILTERS[number];

const PRIORITY_FILTERS = ['any', ...PRIORITIES] as const;
type PriorityFilter = typeof PRIORITY_FILTERS[number];

// A run someone asked for that has shown no result after this long is called late.
// Long enough for Run all: the worker takes the monitors a few at a time.
const RUN_LATE_MS = 180_000;
const DISMISSED_KEY = 'aurora.monitoring.dismissedRequests';

/** A monitor asked for with Create monitor, until it is in the list: being written, or not written and why. */
function RequestRow({ request, canEdit, onRetry, onDismiss }: {
  readonly request: MonitorRequest;
  readonly canEdit: boolean;
  readonly onRetry: () => void;
  readonly onDismiss: () => void;
}) {
  const writing = request.status === 'writing';
  return (
    <div className={LIST_ROW} data-request={request.status}>
      <RowText
        className={COL.monitor}
        title={request.text}
        snippet={writing ? 'Aurora is writing this monitor...' : (request.reason ?? 'Aurora could not write this monitor.')}
        muted
      />
      <span className="shrink-0">
        {writing ? <Tag tone="blue" dot pulse>Writing</Tag> : <Tag tone="amber">Not created</Tag>}
      </span>
      {!writing && (
        <span className="flex shrink-0 items-center gap-1">
          {canEdit && (
            <button type="button" onClick={onRetry} className="rounded-md px-1.5 py-1 text-xs text-zinc-400 transition-colors hover:bg-zinc-800/60 hover:text-zinc-200">
              Try again
            </button>
          )}
          <button type="button" onClick={onDismiss} aria-label="Dismiss" title="Dismiss" className="rounded-md p-1 text-zinc-500 transition-colors hover:bg-zinc-800/60 hover:text-zinc-300">
            <X className="h-3.5 w-3.5" />
          </button>
        </span>
      )}
    </div>
  );
}

// The Monitoring page of legacy Monitoring (MONITORING_VERSION=legacy): checks and standing questions.
function LegacyChecksPage() {
  // While something is in flight (titles being written, a monitor being written, a
  // run someone asked for) the list is asked again every few seconds.
  const [busy, setBusy] = useState(false);
  const { data, isLoading, error, mutate } = useQuery<ChecksResponse>(
    // Deleted monitors (by a person, or by Aurora as duplicates or as only ever wrong) are not listed.
    CHECKS_KEY,
    checksFetcher,
    // No retries: the next poll is the retry. A retry sequence would be cancelled by
    // the poll and restarted, leaving a failing page on "Loading..." for good.
    { staleTime: busy ? 1_000 : 10_000, refreshInterval: busy ? 3_000 : 30_000, retryCount: 0 },
  );
  const checks = data?.checks ?? [];
  const questions = data?.questions ?? [];
  const canEdit = data?.can_edit ?? false;
  const describing = Boolean(data?.describing);

  // Runs asked for with Run now: the run count each monitor had when asked, and when.
  const [asked, setAsked] = useState<Record<string, { count: number; at: number }>>({});
  const [now, setNow] = useState(() => Date.now());
  const runStateOf = (check: Check): RunState => {
    const ask = asked[check.id];
    if (!ask || check.run_count !== ask.count) return 'idle';
    return now - ask.at > RUN_LATE_MS ? 'late' : 'running';
  };
  const waitingOnRuns = checks.some((c) => runStateOf(c) === 'running');

  // A result came back: that run is no longer waited on.
  useEffect(() => {
    setNow(Date.now());
    setAsked((current) => {
      const left = Object.fromEntries(Object.entries(current).filter(([id, ask]) => {
        const check = data?.checks.find((c) => c.id === id);
        return check !== undefined && check.run_count === ask.count;
      }));
      return Object.keys(left).length === Object.keys(current).length ? current : left;
    });
  }, [data]);

  // The cycle icon beside a monitor's last-checked time runs that monitor; the one beside
  // the column's name runs every monitor in the list and asks every question in it. One
  // request for each kind, with one id or many. A monitor that is paused or already
  // running is left out, and so is a question that is being looked into.
  const [runErrors, setRunErrors] = useState<Record<string, string>>({});
  const runnable = (c: Check) => c.state !== 'retired' && !c.paused_reason && runStateOf(c) !== 'running';
  const runThese = async (targets: readonly Check[]) => {
    const wanted = targets.filter(runnable);
    if (!wanted.length) return;
    const failed = (message: string) => setRunErrors((current) => ({
      ...current, ...Object.fromEntries(wanted.map((c) => [c.id, message])),
    }));
    setRunErrors((current) => Object.fromEntries(Object.entries(current).filter(([id]) => !wanted.some((c) => c.id === id))));
    try {
      const res = await fetch('/api/detection/checks/run', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: wanted.map((c) => c.id) }),
      });
      if (!res.ok) {
        failed('could not run');
        return;
      }
      const queued: string[] = (await res.json()).queued ?? [];
      const at = Date.now();
      setAsked((current) => ({
        ...current,
        ...Object.fromEntries(wanted.filter((c) => queued.includes(c.id)).map((c) => [c.id, { count: c.run_count, at }])),
      }));
      setNow(at);
      void mutate();
    } catch {
      failed('could not run');
    }
  };

  // Asking is an investigation for each question, and only so many may start at once.
  // A question that was not started says so on its own row.
  const [askErrors, setAskErrors] = useState<Record<string, string>>({});
  const askable = (q: Question) => q.state !== 'retired' && !q.running;
  const askThese = async (targets: readonly Question[]) => {
    const listed = targets.filter(askable);
    // One whose asker left starts only from its own row, where it has been read.
    const wanted = listed.filter((q) => !q.asker_left);
    const said: Record<string, string> = Object.fromEntries(
      listed.filter((q) => q.asker_left).map((q) => [q.id, ASKER_LEFT]),
    );
    const tell = (message: string, rows: readonly Question[]) => setAskErrors(
      { ...said, ...Object.fromEntries(rows.map((q) => [q.id, message])) },
    );
    tell('', []);
    if (!wanted.length) return;
    try {
      const res = await fetch('/api/detection/questions/run', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: wanted.map((q) => q.id) }),
      });
      if (!res.ok) {
        tell('could not ask', wanted);
        return;
      }
      const queued: string[] = (await res.json()).queued ?? [];
      tell(NOT_STARTED, wanted.filter((q) => !queued.includes(q.id)));
      void mutate();
    } catch {
      tell('could not ask', wanted);
    }
  };
  const forgetAskError = (id: string) => setAskErrors(
    (current) => Object.fromEntries(Object.entries(current).filter(([asked]) => asked !== id)),
  );

  // Requests that produced nothing stay until dismissed; the choice is kept in this browser.
  const [dismissed, setDismissed] = useState<string[]>([]);
  useEffect(() => {
    try {
      setDismissed(JSON.parse(window.localStorage.getItem(DISMISSED_KEY) ?? '[]'));
    } catch {
      setDismissed([]);
    }
  }, []);
  const dismiss = (id: string) => {
    const next = [...dismissed, id].slice(-50);
    setDismissed(next);
    try { window.localStorage.setItem(DISMISSED_KEY, JSON.stringify(next)); } catch { /* private mode: it comes back on reload */ }
  };
  const requests = (data?.requests ?? []).filter((r) => r.status === 'writing' || !dismissed.includes(r.id));
  const writing = requests.some((r) => r.status === 'writing');

  const inFlight = describing || writing || waitingOnRuns || questions.some((q) => q.running);
  useEffect(() => { setBusy(inFlight); }, [inFlight]);

  const [creating, setCreating] = useState<string | null>(null);  // the text the dialog opens with, or closed

  // Nothing here shows actions, but listing them is what gives an org its built-in
  // ones, among them the Monitoring Coverage Scan that writes these monitors. So the
  // list is still read from this page, in the background.
  useQuery<unknown[]>(data?.enabled ? ACTIONS_KEY : null, actionsFetcher, { staleTime: 60_000, retryCount: 2 });

  // The filters, kept in the URL like the incidents list's.
  const [statusParam, setStatus] = useUrlParam('status', 'all');
  const [priorityParam, setPriority] = useUrlParam('priority', 'any');
  const [query, setQuery] = useUrlParam('q', '');
  const status = (STATUS_FILTERS as readonly string[]).includes(statusParam) ? (statusParam as StatusFilter) : 'all';
  const priority = (PRIORITY_FILTERS as readonly string[]).includes(priorityParam) ? (priorityParam as PriorityFilter) : 'any';
  const filtered = status !== 'all' || priority !== 'any' || query !== '';
  const clearFilters = () => { setStatus('all'); setPriority('any'); setQuery(''); };
  const words = query.trim().toLowerCase();
  // Search and priority narrow the list; the status counts are counts of what is left.
  const matching = checks.filter((c) => (
    (!words || `${c.title ?? ''} ${c.name} ${c.prediction} ${c.asset}`.toLowerCase().includes(words))
    && (priority === 'any' || c.priority === priority)
  ));
  const matchingQuestions = questions.filter((q) => (
    (!words || `${q.title} ${q.question} ${q.answer ?? ''}`.toLowerCase().includes(words))
    && (priority === 'any' || q.priority === priority)
  ));
  const countOf = (health: Health) => (
    matching.filter((c) => healthOf(c) === health).length
    + matchingQuestions.filter((q) => questionHealth(q) === health).length
  );
  const shown = matching.filter((c) => status === 'all' || healthOf(c) === status);
  const shownQuestions = matchingQuestions.filter((q) => status === 'all' || questionHealth(q) === status);

  const { sort, toggle } = useTableSort();
  // Monitors and questions are one list. With no sort chosen: questions first, the
  // ones with a problem leading, then the monitors in the order the server sends.
  // With a sort chosen, both kinds are ordered together by that column.
  type Item = { readonly kind: 'question'; readonly question: Question } | { readonly kind: 'check'; readonly check: Check };
  const questionItems: Item[] = (sort
    ? shownQuestions
    : [...shownQuestions].sort((a, b) => HEALTH_RANK[questionHealth(b)] - HEALTH_RANK[questionHealth(a)])
  ).map((question) => ({ kind: 'question', question }));
  const checkItems: Item[] = shown.map((check) => ({ kind: 'check', check }));
  const pick = <T,>(item: Item, forQuestion: (q: Question) => T, forCheck: (c: Check) => T): T => (
    item.kind === 'question' ? forQuestion(item.question) : forCheck(item.check)
  );
  const items = sortRows<Item>([...questionItems, ...checkItems], sort, {
    monitor: (i) => pick(i, (q) => q.title, (c) => c.title ?? c.name),
    system: (i) => pick(i, () => '', (c) => c.asset),
    priority: (i) => pick(i, (q) => PRIORITY_RANK[q.priority ?? ''] ?? 0, (c) => PRIORITY_RANK[c.priority ?? ''] ?? 0),
    status: (i) => pick(i, (q) => HEALTH_RANK[questionHealth(q)], (c) => HEALTH_RANK[healthOf(c)]),
    checked: (i) => pick(
      i,
      (q) => (q.last_run_at ? new Date(q.last_run_at).getTime() : 0),
      (c) => (c.last_run_at ? new Date(c.last_run_at).getTime() : 0),
    ),
  });
  // Each kind alone, in the order shown: what the header icon runs and asks.
  const rows = items.flatMap((i) => (i.kind === 'check' ? [i.check] : []));
  const questionRows = items.flatMap((i) => (i.kind === 'question' ? [i.question] : []));

  const requestRows = requests.map((request) => (
    <RequestRow
      key={request.id} request={request} canEdit={canEdit}
      onRetry={() => { dismiss(request.id); setCreating(request.text); }}
      onDismiss={() => dismiss(request.id)}
    />
  ));

  const renderBody = () => {
    if (isLoading) return <div className="text-sm text-zinc-500 py-12 text-center">Loading...</div>;
    // One failed poll does not take the list away: what was last loaded stays until the next poll.
    if (error && !data) return <div className="text-sm text-red-400 py-12 text-center">Could not load monitors.</div>;
    if (data && !data.enabled) {
      return (
        <div className="text-sm text-zinc-500 py-12 text-center">
          Monitoring is turned off on this install (DETECTION_CHECKS_ENABLED).
        </div>
      );
    }
    if (checks.length === 0 && questions.length === 0 && requests.length === 0) {
      return (
        <div className={`${SURFACE} flex flex-col items-center justify-center py-16 text-center`}>
          <Radar className="h-8 w-8 text-zinc-700 mb-3" />
          <p className="text-sm text-zinc-500">Aurora is not running any monitors yet</p>
          <p className="text-xs text-zinc-600 mt-1 max-w-sm">
            Aurora writes a monitor when an investigation shows what would have caught a problem earlier.
            {canEdit ? ' Create monitor asks it for one.' : ''}
          </p>
        </div>
      );
    }
    if (rows.length === 0 && questionRows.length === 0 && requests.length === 0) {
      return (
        <div className="py-12 text-center">
          <p className="text-sm text-zinc-400">No monitors match these filters</p>
          <Button variant="outline" size="sm" className="mt-3" onClick={clearFilters}>Clear filters</Button>
        </div>
      );
    }
    return (
      <List
        header={
          <ListHeader>
            <span className={COL.monitor}><SortHeader label="Monitor" sortKey="monitor" sort={sort} onToggle={toggle} /></span>
            <span className={COL.system}><SortHeader label="System" sortKey="system" sort={sort} onToggle={toggle} /></span>
            <span className={COL.priority}><SortHeader label="Priority" sortKey="priority" natural="desc" sort={sort} onToggle={toggle} /></span>
            <span className={COL.status}><SortHeader label="Status" sortKey="status" natural="desc" sort={sort} onToggle={toggle} /></span>
            {/* The name sits over the times, and the icon over the rows' icons: it runs every
                monitor and asks every question in the list as it is filtered now. */}
            <span className={`${COL.checked} flex items-center justify-end gap-1.5`}>
              <SortHeader label="Last checked" sortKey="checked" natural="desc" align="right" sort={sort} onToggle={toggle} />
              {canEdit && (
                <button
                  type="button"
                  onClick={() => { void runThese(rows); void askThese(questionRows); }}
                  disabled={!rows.some(runnable) && !questionRows.some(askable)}
                  aria-label="Run every monitor and ask every question now"
                  title="Run every monitor and ask every question in this list now"
                  className="shrink-0 rounded p-1 text-zinc-500 transition-colors hover:bg-zinc-800/60 hover:text-zinc-200 disabled:cursor-default disabled:hover:bg-transparent disabled:hover:text-zinc-500"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${rows.some((c) => runStateOf(c) === 'running') || questionRows.some((q) => q.running) ? 'animate-spin' : ''}`} />
                </button>
              )}
            </span>
            <span className={COL.end} />
          </ListHeader>
        }
      >
        {requestRows}
        {items.map((item) => (item.kind === 'question' ? (
          <QuestionRow
            key={item.question.id} question={item.question} canEdit={canEdit}
            askError={askErrors[item.question.id] ?? ''}
            onChanged={() => { forgetAskError(item.question.id); void mutate(); }}
          />
        ) : (
          <CheckRow
            key={item.check.id} check={item.check} canEdit={canEdit}
            runState={runStateOf(item.check)} runError={runErrors[item.check.id] ?? ''}
            onRun={(c) => runThese([c])} onChanged={() => mutate()}
          />
        )))}
      </List>
    );
  };

  return (
    <PageShell>
      <PageHeader
        title="Monitoring"
        // In the title row, which has a fixed height: the list does not move when these come and go.
        actions={data?.enabled ? (
          <>
            {describing && checks.length > 0 && (
              <span className="text-xs text-zinc-500">Aurora is writing plain titles for new monitors...</span>
            )}
            {canEdit && (
              <HeaderButton onClick={() => setCreating('')} icon={Plus} primary>Create monitor</HeaderButton>
            )}
          </>
        ) : undefined}
      />
      {(checks.length > 0 || questions.length > 0) && (
        <FilterBar
          filtered={filtered} onClear={clearFilters}
          end={<ListSearch value={query} onChange={setQuery} label="Search monitors" />}
        >
          <FilterPills
            label="Status"
            value={status}
            onChange={setStatus}
            options={STATUS_FILTERS.map((value) => {
              const count = value === 'all' ? matching.length + matchingQuestions.length : countOf(value);
              // A status with nothing in it is not a choice: it would only show an empty list.
              return { value, label: value === 'all' ? 'All' : HEALTH_LABEL[value], count, disabled: value !== 'all' && count === 0 };
            })}
          />
          <FilterPills
            label="Priority"
            value={priority}
            onChange={setPriority}
            options={PRIORITY_FILTERS.map((value) => ({ value, label: PRIORITY_LABEL[value] }))}
          />
        </FilterBar>
      )}

      {renderBody()}

      <CreateMonitorDialog
        open={creating !== null}
        initialText={creating ?? ''}
        onClose={() => setCreating(null)}
        onRequested={() => mutate()}
      />
    </PageShell>
  );
}

// The install's MONITORING_VERSION picks the page: monitors that are Actions (the
// default), the legacy checks, or no Monitoring page at all.
export default function ChecksPage() {
  const version = useMonitoringVersion();
  if (version === undefined) return null;
  if (version === 'off') notFound();
  return version === 'legacy' ? <LegacyChecksPage /> : <MonitorsPage />;
}
