'use client';

import { useEffect, useState } from 'react';
import { Plus, Radar, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useQuery } from '@/lib/query';
import { useUser } from '@/hooks/useAuthHooks';
import { canWrite } from '@/lib/roles';
import { FilterBar, HeaderButton, PageHeader, PageShell } from '@/components/page/PageShell';
import { FilterPills, List, ListHeader, ListSearch, SortHeader, SURFACE } from '@/components/ui/list';
import { sortRows, useTableSort } from '@/hooks/useTableSort';
import { useUrlParam } from '@/hooks/useUrlParam';
import { CreateMonitorDialog } from './create-monitor';
import { NOT_STARTED, QuestionRow, questionHealth } from './question-row';
import { COL, HEALTH_LABEL, HEALTH_RANK, PRIORITY_LABEL, PRIORITY_RANK, type Health } from './row';
import { PRIORITIES, notifyMakerOf, type ActionItem, type ChecksResponse, type Question } from './types';

// A monitor is an Action that runs on a schedule. The page says "monitor".
const ACTIONS_KEY = '/api/actions';

/** An Action as a row shows it. */
function toRow(a: ActionItem): Question {
  const running = a.last_run_status === 'pending' || a.last_run_status === 'running';
  let status: Question['status'] = null;
  if (a.last_run_status === 'error') status = 'error';
  else if (a.last_run_status === 'success') {
    status = 'unknown';
    if (a.last_verdict === 'ok') status = 'ok';
    else if (a.last_verdict === 'problem') status = 'problem';
  }
  return {
    id: a.id,
    question: a.instructions,
    title: a.name,
    priority: null,
    interval_seconds: Number(a.trigger_config?.interval_seconds) || 3600,
    state: 'live',
    enabled: a.enabled !== false,
    muted_until: new Date(a.trigger_config?.muted_until ?? 0) > new Date() ? a.trigger_config?.muted_until ?? null : null,
    status,
    answer: a.last_summary ?? null,
    last_run_at: a.last_run_at,
    running,
    session_id: a.last_run_session_id ?? null,
    maker: a.created_by_name ?? null,
    by_aurora: a.made_by_aurora === true,
    why: a.made_why || null,
    is_part: Boolean(a.part_of),
    parts: a.parts ?? 0,
    notify_maker: notifyMakerOf(a.trigger_config?.notify_maker),
    has_checks: a.has_checks === true,
    checks: a.checks ?? [],
    started_by: a.last_run_started_by ?? null,
  };
}

async function monitorsFetcher(key: string, signal: AbortSignal): Promise<ChecksResponse> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load monitors: ${res.status}`);
  const data = await res.json();
  const actions: ActionItem[] = data.actions || [];
  return { questions: actions.filter((a) => !a.is_system && a.trigger_config?.monitor === true).map(toRow) };
}

// The status filter: every state a listed monitor can be in.
const STATUS_FILTERS = ['all', 'firing', 'error', 'stale', 'ok', 'paused', 'pending'] as const;
type StatusFilter = typeof STATUS_FILTERS[number];
// Those rows' badges say "Watching" or "Being studied", never "Pending".
const STATUS_FILTER_LABEL: Record<StatusFilter, string> = { ...HEALTH_LABEL, all: 'All', pending: 'Not run yet' };

const PRIORITY_FILTERS = ['any', ...PRIORITIES] as const;
type PriorityFilter = typeof PRIORITY_FILTERS[number];

export default function ChecksPage() {
  // While a run is in flight the list is asked again every few seconds.
  const [busy, setBusy] = useState(false);
  const { data, isLoading, error, mutate } = useQuery<ChecksResponse>(
    ACTIONS_KEY,
    monitorsFetcher,
    // No retries: the next poll is the retry. A retry sequence would be cancelled by
    // the poll and restarted, leaving a failing page on "Loading..." for good.
    { staleTime: busy ? 1_000 : 10_000, refreshInterval: busy ? 3_000 : 30_000, retryCount: 0 },
  );
  const questions = data?.questions ?? [];
  // Editors and admins may create, run and delete; the server refuses everyone else.
  const { user } = useUser();
  const canEdit = canWrite(user?.role);

  // The cycle icon beside a monitor's last-checked time runs that monitor; the one beside
  // the column's name runs every monitor in the list. A monitor that is already running is
  // left out. One that was not started says so on its own row.
  const [askErrors, setAskErrors] = useState<Record<string, string>>({});
  const askable = (q: Question) => q.state !== 'retired' && !q.running;
  const askThese = async (targets: readonly Question[]) => {
    const wanted = targets.filter(askable);
    if (!wanted.length) return;
    setAskErrors({});
    const results = await Promise.all(wanted.map(async (q) => {
      try {
        const res = await fetch(`/api/actions/${encodeURIComponent(q.id)}/run`, { method: 'POST', credentials: 'include' });
        let message = '';
        if (!res.ok) message = res.status === 429 ? NOT_STARTED : 'could not run';
        return [q.id, message] as const;
      } catch {
        return [q.id, 'could not run'] as const;
      }
    }));
    setAskErrors(Object.fromEntries(results.filter(([, message]) => message)));
    void mutate();
  };
  const forgetAskError = (id: string) => setAskErrors(
    (current) => Object.fromEntries(Object.entries(current).filter(([asked]) => asked !== id)),
  );

  const inFlight = questions.some((q) => q.running);
  useEffect(() => { setBusy(inFlight); }, [inFlight]);

  const [creating, setCreating] = useState<string | null>(null);  // the text the dialog opens with, or closed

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
  const matchingQuestions = questions.filter((q) => (
    (!words || `${q.title} ${q.question} ${q.answer ?? ''}`.toLowerCase().includes(words))
    && (priority === 'any' || q.priority === priority)
  ));
  const countOf = (health: Health) => matchingQuestions.filter((q) => questionHealth(q) === health).length;
  const shownQuestions = matchingQuestions.filter((q) => status === 'all' || questionHealth(q) === status);

  const { sort, toggle } = useTableSort();
  // With no sort chosen the ones with a problem lead. With a sort chosen, that column orders them.
  const questionRows = sortRows<Question>(
    sort ? shownQuestions : [...shownQuestions].sort((a, b) => HEALTH_RANK[questionHealth(b)] - HEALTH_RANK[questionHealth(a)]),
    sort,
    {
      monitor: (q) => q.title,
      system: () => '',
      priority: (q) => PRIORITY_RANK[q.priority ?? ''] ?? 0,
      status: (q) => HEALTH_RANK[questionHealth(q)],
      checked: (q) => (q.last_run_at ? new Date(q.last_run_at).getTime() : 0),
    },
  );

  const renderBody = () => {
    if (isLoading) return <div className="text-sm text-zinc-500 py-12 text-center">Loading...</div>;
    // One failed poll does not take the list away: what was last loaded stays until the next poll.
    if (error && !data) return <div className="text-sm text-red-400 py-12 text-center">Could not load monitors.</div>;
    if (questions.length === 0) {
      return (
        <div className={`${SURFACE} flex flex-col items-center justify-center py-16 text-center`}>
          <Radar className="h-8 w-8 text-zinc-700 mb-3" />
          <p className="text-sm text-zinc-500">Aurora is not running any monitors yet</p>
          {canEdit && (
            <p className="text-xs text-zinc-600 mt-1 max-w-sm">
              Create monitor adds one: say what to watch in a sentence.
            </p>
          )}
        </div>
      );
    }
    if (questionRows.length === 0) {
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
                monitor in the list as it is filtered now. */}
            <span className={`${COL.checked} flex items-center justify-end gap-1.5`}>
              <SortHeader label="Last checked" sortKey="checked" natural="desc" align="right" sort={sort} onToggle={toggle} />
              {canEdit && (
                <button
                  type="button"
                  onClick={() => { void askThese(questionRows); }}
                  disabled={!questionRows.some(askable)}
                  aria-label="Run every monitor now"
                  title="Run every monitor in this list now"
                  className="shrink-0 rounded p-1 text-zinc-500 transition-colors hover:bg-zinc-800/60 hover:text-zinc-200 disabled:cursor-default disabled:hover:bg-transparent disabled:hover:text-zinc-500"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${questionRows.some((q) => q.running) ? 'animate-spin' : ''}`} />
                </button>
              )}
            </span>
            <span className={COL.end} />
          </ListHeader>
        }
      >
        {questionRows.map((question) => (
          <QuestionRow
            key={question.id} question={question} canEdit={canEdit}
            askError={askErrors[question.id] ?? ''}
            onChanged={() => { forgetAskError(question.id); void mutate(); }}
          />
        ))}
      </List>
    );
  };

  return (
    <PageShell>
      <PageHeader
        title="Monitoring"
        // In the title row, which has a fixed height: the list does not move when these come and go.
        actions={canEdit ? (
          <HeaderButton onClick={() => setCreating('')} icon={Plus} primary>Create monitor</HeaderButton>
        ) : undefined}
      />
      {questions.length > 0 && (
        <FilterBar
          filtered={filtered} onClear={clearFilters}
          end={<ListSearch value={query} onChange={setQuery} label="Search monitors" />}
        >
          <FilterPills
            label="Status"
            value={status}
            onChange={setStatus}
            options={STATUS_FILTERS.map((value) => {
              const count = value === 'all' ? matchingQuestions.length : countOf(value);
              // A status with nothing in it is not a choice: it would only show an empty list.
              return { value, label: STATUS_FILTER_LABEL[value], count, disabled: value !== 'all' && count === 0 };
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
