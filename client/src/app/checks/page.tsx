'use client';

import { useState } from 'react';
import { ChevronDown, ChevronRight, Radar } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useQuery } from '@/lib/query';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { FilterBar, PageHeader, PageShell } from '@/components/page/PageShell';
import { ClearFilters, FilterPills, List, ListHeader, ListSearch, LIST_ROW, LIST_ROW_HOVER, RowText, SortHeader, SURFACE } from '@/components/ui/list';
import { sortRows, useTableSort } from '@/hooks/useTableSort';
import { useUrlParam } from '@/hooks/useUrlParam';
import { Tag, type Tone } from '@/components/ui/tag';
import AuroraInSlack from './AuroraInSlack';

const CHECKS_KEY = '/api/detection/checks';
const ACTIONS_KEY = '/api/actions';

interface ChecksResponse {
  enabled: boolean;
  checks: Check[];
  can_edit: boolean;
}

async function checksFetcher(key: string, signal: AbortSignal): Promise<ChecksResponse> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load checks: ${res.status}`);
  const data = await res.json();
  return { enabled: data.enabled !== false, checks: data.checks || [], can_edit: Boolean(data.can_edit) };
}

// Stores the same shape the Actions page stores under this key (the cache is keyed by URL).
async function actionsFetcher(key: string, signal: AbortSignal): Promise<unknown[]> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load actions: ${res.status}`);
  const data = await res.json();
  return data.actions || [];
}

type CheckState = 'silent' | 'proven' | 'retired';

interface Check {
  id: string;
  name: string;
  state: CheckState;
  revision: number;
  origin: { kind?: string; ref?: string };
  prediction: string;
  asset: string;
  pattern: string;
  provider: string;
  target: string;
  command: string;
  assertion: { expect: string; op: string; value: string | number | null };
  interval_seconds: number;
  run_count: number;
  fail_count: number;
  error_count: number;
  consecutive_errors: number;
  hit_count: number;
  false_fire_count: number;
  last_status: 'pass' | 'fail' | 'error' | null;
  last_observed?: string | null;
  last_run_at: string | null;
  retired_reason: string | null;
  person_vouched?: boolean;
  paused_reason?: string | null;
}

const ORIGIN_WORDS: Record<string, string> = {
  incident: 'Written after an incident',
  miss: 'Written after a problem Aurora missed',
  graph: 'Default check for this kind of asset',
  explore: 'Aurora noticed something while exploring',
  gap: 'Nothing else was monitoring this',
  person: 'Someone asked Aurora to watch this',
};

// What the badge shows is the check's health, in the words any monitor uses.
// Whether a firing check may open a case is said separately, in a sentence.
type Health = 'ok' | 'firing' | 'error' | 'pending' | 'paused' | 'retired';

const HEALTH_LABEL: Record<Health, string> = {
  ok: 'OK', firing: 'Firing', error: 'Error', pending: 'Pending', paused: 'Paused', retired: 'Retired',
};

const HEALTH_TONES: Record<Health, Tone> = {
  ok: 'green', firing: 'red', error: 'amber', pending: 'zinc', paused: 'sky', retired: 'zinc',
};

// The status filter: every state a listed check can be in.
const STATUS_FILTERS = ['all', 'firing', 'error', 'ok', 'paused', 'pending'] as const;
type StatusFilter = typeof STATUS_FILTERS[number];

// Sorted high to low, the checks that need a look come first.
const HEALTH_RANK: Record<Health, number> = { firing: 5, error: 4, paused: 3, pending: 2, ok: 1, retired: 0 };

/** Column widths: the header row and the rows use the same ones. */
const COL = {
  check: 'min-w-0 flex-1',
  asset: 'hidden w-56 shrink-0 lg:block',
  status: 'w-20 shrink-0',
  checked: 'w-28 shrink-0 text-right',
  end: 'flex w-7 shrink-0 justify-center',
} as const;

const HEALTH_HINTS: Record<Health, string> = {
  ok: 'The last run was healthy',
  firing: 'The last run found the problem this check looks for',
  error: 'The check itself could not run or could not read its output',
  pending: 'Not run yet',
  paused: 'Not running until an editor resumes it',
  retired: 'No longer runs',
};

function healthOf(check: Check): Health {
  if (check.state === 'retired') return 'retired';
  if (check.paused_reason) return 'paused';
  if (check.last_status === 'fail') return 'firing';
  if (check.last_status === 'error') return 'error';
  return check.last_status === 'pass' ? 'ok' : 'pending';
}

function onFiring(check: Check): string {
  if (check.state === 'proven' && check.person_vouched) return 'Opens an incident when it fires, because a person asked for that';
  if (check.state === 'proven') return 'Opens an incident when it fires';
  if (check.state === 'silent') return 'Records only for now: it has not caught enough real incidents to notify anyone';
  return 'Stopped';
}

function every(seconds: number): string {
  if (seconds % 3600 === 0) return `every ${seconds / 3600}h`;
  return `every ${Math.round(seconds / 60)}m`;
}

const OP_WORDS: Record<string, string> = {
  lt: 'is below', lte: 'is at most', gt: 'is above', gte: 'is at least', eq: 'is', ne: 'is not',
  contains: 'contains', not_contains: 'does not contain', empty: 'is empty', not_empty: 'is not empty',
};

function healthyWhen(a: Check['assertion']): string {
  const subject = a.expect === 'lines' ? 'number of output lines' : 'output';
  const words = OP_WORDS[a.op] ?? a.op;
  return a.value === null || a.value === undefined ? `${subject} ${words}` : `${subject} ${words} ${a.value}`;
}

function Field({ label, children }: { readonly label: string; readonly children: React.ReactNode }) {
  return (
    <div>
      <p className="text-[11px] uppercase tracking-wide text-zinc-600 mb-1">{label}</p>
      <div className="text-xs text-zinc-300">{children}</div>
    </div>
  );
}

function CheckRow({ check, canEdit, onChanged }: {
  readonly check: Check;
  readonly canEdit: boolean;
  readonly onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState('');
  const [trusting, setTrusting] = useState(false);
  const health = healthOf(check);

  const act = async (what: 'vouch' | 'resume') => {
    setTrusting(true);
    setStopError('');
    try {
      const res = await fetch(`/api/detection/checks/${check.id}/${what}`, { method: 'POST', credentials: 'include' });
      if (!res.ok) throw new Error(String(res.status));
      onChanged();
    } catch {
      setStopError('Could not change this check.');
    } finally {
      setTrusting(false);
    }
  };

  const stop = async () => {
    setStopping(true);
    setStopError('');
    try {
      const res = await fetch(`/api/detection/checks/${check.id}/retire`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason: 'Stopped from the Checks page.' }),
      });
      if (!res.ok) throw new Error(String(res.status));
      onChanged();
    } catch {
      setStopError('Could not stop this check.');
    } finally {
      setStopping(false);
      setConfirming(false);
    }
  };
  const origin = ORIGIN_WORDS[check.origin?.kind ?? ''] ?? 'Origin not recorded';
  const Chevron = open ? ChevronDown : ChevronRight;

  return (
    <div>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        className={`${LIST_ROW} ${LIST_ROW_HOVER} w-full text-left`}
      >
        <RowText className={COL.check} title={check.name} snippet={check.prediction} muted={health === 'retired'} />
        <span className={`${COL.asset} truncate text-zinc-500`}>{check.asset}</span>
        <span className={`${COL.status} ${health === 'retired' ? 'opacity-60' : ''}`}>
          <Tag tone={HEALTH_TONES[health]} title={HEALTH_HINTS[health]}>{HEALTH_LABEL[health]}</Tag>
        </span>
        <span className={`${COL.checked} text-xs tabular-nums text-zinc-500`}>
          {check.last_run_at ? formatTimeAgo(check.last_run_at) : 'not run yet'}
        </span>
        <span className={COL.end}><Chevron className="h-4 w-4 text-zinc-600" /></span>
      </button>

      {open && (
        <div className="space-y-4 border-t border-zinc-800/60 px-2 pb-5 pt-4">
          <Field label="What it watches">{check.prediction}</Field>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <Field label="When it fires">{onFiring(check)}</Field>
            <Field label="Why it exists">
              {origin}{check.origin?.ref ? ` (${check.origin.ref})` : ''}
            </Field>
            <Field label="Kind">{check.pattern} · {check.provider}{check.target ? ` (${check.target})` : ''} · {every(check.interval_seconds)}</Field>
            <Field label="Healthy when">{healthyWhen(check.assertion)}</Field>
            {check.last_observed !== undefined && (
              <Field label="Last value seen">{check.last_observed || '—'}</Field>
            )}
            <Field label="Record">
              {check.run_count} {check.run_count === 1 ? 'run' : 'runs'} · {check.fail_count} failing · {check.error_count} errors · revision {check.revision}
            </Field>
            <Field label="When it fired">{check.hit_count} real · {check.false_fire_count} false</Field>
            {check.retired_reason && <Field label="Retired because">{check.retired_reason}</Field>}
          </div>
          <Field label="Command">
            <pre className="whitespace-pre-wrap break-all font-mono text-[11px] text-zinc-400 bg-zinc-950/60 border border-zinc-800/80 rounded-lg p-3">{check.command}</pre>
          </Field>
          {canEdit && check.state !== 'retired' && (
            <div className="flex items-center gap-2">
              {confirming ? (
                <>
                  <span className="text-xs text-zinc-400">Stop this check? Its record is kept and Aurora will not recreate it.</span>
                  <Button variant="destructive" size="sm" disabled={stopping} onClick={stop}>
                    {stopping ? 'Stopping...' : 'Stop check'}
                  </Button>
                  <Button variant="outline" size="sm" disabled={stopping} onClick={() => setConfirming(false)}>
                    Cancel
                  </Button>
                </>
              ) : (
                <>
                  {check.paused_reason && (
                    <Button
                      variant="outline" size="sm" disabled={trusting} onClick={() => act('resume')}
                      title="It runs again on its schedule, with your access."
                    >
                      {trusting ? 'Saving...' : 'Resume this check'}
                    </Button>
                  )}
                  {check.state === 'silent' && !check.paused_reason && (
                    <Button
                      variant="outline" size="sm" disabled={trusting} onClick={() => act('vouch')}
                      title="You vouch for this check: it opens an incident the next time it fires, without waiting to earn that from its record. Two fires in a row on nothing turn this back off."
                    >
                      {trusting ? 'Saving...' : 'Open incidents when it fires'}
                    </Button>
                  )}
                  <Button variant="outline" size="sm" onClick={() => setConfirming(true)}>Stop this check</Button>
                </>
              )}
              {stopError && <span className="text-xs text-red-400">{stopError}</span>}
            </div>
          )}
          {check.paused_reason && check.state !== 'retired' && (
            <p className="text-xs text-sky-400">Paused. {check.paused_reason}</p>
          )}
          {check.consecutive_errors >= 3 && (
            <p className="text-xs text-amber-400">
              This check has not been able to run {check.consecutive_errors} times in a row. An error is never counted as healthy.
            </p>
          )}
        </div>
      )}
    </div>
  );
}

export default function ChecksPage() {
  const { data, isLoading, error, mutate } = useQuery<ChecksResponse>(
    // Retired checks (stopped by a person, or by Aurora as duplicates or as only ever wrong) are not listed.
    CHECKS_KEY,
    checksFetcher,
    // No retries: the next poll is the retry. A retry sequence would be cancelled by
    // the poll and restarted, leaving a failing page on "Loading..." for good.
    { staleTime: 10_000, refreshInterval: 30_000, retryCount: 0 },
  );
  const checks = data?.checks ?? [];
  const canEdit = data?.can_edit ?? false;

  // Nothing here shows actions, but listing them is what gives an org its built-in
  // ones, among them the Monitoring Coverage Scan that writes these checks. So the
  // list is still read from this page, in the background.
  useQuery<unknown[]>(data?.enabled ? ACTIONS_KEY : null, actionsFetcher, { staleTime: 60_000, retryCount: 2 });

  // The filters, kept in the URL like the incidents list's.
  const [statusParam, setStatus] = useUrlParam('status', 'all');
  const [query, setQuery] = useUrlParam('q', '');
  const status = (STATUS_FILTERS as readonly string[]).includes(statusParam) ? (statusParam as StatusFilter) : 'all';
  const words = query.trim().toLowerCase();
  // Search narrows the list; the status counts are counts of what is left.
  const matching = checks.filter((c) => !words || `${c.name} ${c.prediction} ${c.asset}`.toLowerCase().includes(words));
  const countOf = (health: Health) => matching.filter((c) => healthOf(c) === health).length;
  const shown = matching.filter((c) => status === 'all' || healthOf(c) === status);

  const { sort, toggle } = useTableSort();
  // No sort chosen: the order the server sends.
  const rows = sortRows(shown, sort, {
    check: (c) => c.name,
    asset: (c) => c.asset,
    status: (c) => HEALTH_RANK[healthOf(c)],
    checked: (c) => (c.last_run_at ? new Date(c.last_run_at).getTime() : 0),
  });

  const renderBody = () => {
    if (isLoading) return <div className="text-sm text-zinc-500 py-12 text-center">Loading...</div>;
    if (error) return <div className="text-sm text-red-400 py-12 text-center">Could not load checks.</div>;
    if (data && !data.enabled) {
      return (
        <div className="text-sm text-zinc-500 py-12 text-center">
          Checks are turned off on this install (DETECTION_CHECKS_ENABLED).
        </div>
      );
    }
    if (checks.length === 0) {
      return (
        <div className={`${SURFACE} flex flex-col items-center justify-center py-16 text-center`}>
          <Radar className="h-8 w-8 text-zinc-700 mb-3" />
          <p className="text-sm text-zinc-500">Aurora is not running any checks yet</p>
          <p className="text-xs text-zinc-600 mt-1 max-w-sm">
            Aurora writes a check when an investigation shows what would have caught a problem earlier. You can also ask it to watch something.
          </p>
        </div>
      );
    }
    if (rows.length === 0) {
      return (
        <div className="py-12 text-center">
          <p className="text-sm text-zinc-400">No checks match these filters</p>
          <Button variant="outline" size="sm" className="mt-3" onClick={() => { setStatus('all'); setQuery(''); }}>Clear filters</Button>
        </div>
      );
    }
    return (
      <List
        header={
          <ListHeader>
            <span className={COL.check}><SortHeader label="Check" sortKey="check" sort={sort} onToggle={toggle} /></span>
            <span className={COL.asset}><SortHeader label="Asset" sortKey="asset" sort={sort} onToggle={toggle} /></span>
            <span className={COL.status}><SortHeader label="Status" sortKey="status" natural="desc" sort={sort} onToggle={toggle} /></span>
            <span className={COL.checked}><SortHeader label="Last checked" sortKey="checked" natural="desc" align="right" sort={sort} onToggle={toggle} /></span>
            <span className={COL.end} />
          </ListHeader>
        }
      >
        {rows.map((check) => (
          <CheckRow key={check.id} check={check} canEdit={canEdit} onChanged={() => mutate()} />
        ))}
      </List>
    );
  };

  return (
    <PageShell>
      <PageHeader title="Monitoring" />
      {checks.length > 0 && (
        <FilterBar
          end={
            <>
              <ListSearch value={query} onChange={setQuery} label="Search checks" />
            </>
          }
        >
          <FilterPills
            label="Status"
            value={status}
            onChange={setStatus}
            options={STATUS_FILTERS.map((value) => {
              const count = value === 'all' ? matching.length : countOf(value);
              // A status with nothing in it is not a choice: it would only show an empty list.
              return { value, label: value === 'all' ? 'All' : HEALTH_LABEL[value], count, disabled: value !== 'all' && count === 0 };
            })}
          />
          {(status !== 'all' || query !== '') && <ClearFilters onClear={() => { setStatus('all'); setQuery(''); }} />}
        </FilterBar>
      )}

      {renderBody()}
      {data?.enabled !== false && <AuroraInSlack />}
    </PageShell>
  );
}
