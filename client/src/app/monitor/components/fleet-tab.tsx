'use client';

import { useState, useCallback } from 'react';
import {
  Activity, CheckCircle2, XCircle, Clock, Loader2,
  ChevronDown, ChevronRight, Zap, AlertTriangle, Lightbulb,
  ExternalLink, Search, Shield,
} from 'lucide-react';
import { useQuery, jsonFetcher } from '@/lib/query';
import { FilterPills, List, ListHeader, LIST_ROW, LIST_ROW_HOVER, RowText, SortHeader } from '@/components/ui/list';
import { sortRows, useTableSort } from '@/hooks/useTableSort';
import { MarkdownRenderer } from '@/components/ui/markdown-renderer';
import { SeverityTag, Tag, type Tone } from '@/components/ui/tag';
import {
  StatCard, StatCardSkeleton, EmptyState,
  formatDuration, type Period,
} from './charts';

/** Column widths: the header row and the rows use the same ones. */
const COL = {
  run: 'min-w-0 flex-1',
  source: 'hidden w-28 shrink-0 xl:block',
  severity: 'w-20 shrink-0',
  status: 'w-28 shrink-0',
  duration: 'hidden w-20 shrink-0 text-right md:block',
  started: 'w-20 shrink-0 text-right',
  end: 'flex w-7 shrink-0 justify-center',
} as const;

const SEVERITY_RANK: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1 };

interface FleetSummary {
  total_agent_runs: number;
  active_count: number;
  completed_count: number;
  error_count: number;
  avg_rca_duration_seconds: number | null;
  critical_count: number;
  high_count: number;
}

interface FleetRun {
  incident_id: string;
  alert_title: string | null;
  alert_service: string | null;
  aurora_status: string;
  severity: string | null;
  source_type: string;
  started_at: string;
  analyzed_at: string | null;
  updated_at: string;
  incident_status: string | null;
  aurora_summary: string | null;
  duration_seconds: number | null;
  session_id: string;
  suggestion_count: number;
  fix_titles: string | null;
  diagnostic_titles: string | null;
  mitigation_titles: string | null;
  correlated_alert_count: number | null;
}

interface ActivityEvent {
  event_type: string;
  label: string;
  status: string;
  event_time: string;
  duration_ms: number | null;
  detail: string | null;
  error_message: string | null;
}

const STATUS_FILTERS = [
  { label: 'All', value: '' },
  { label: 'Running', value: 'running' },
  { label: 'Complete', value: 'complete' },
  { label: 'Error', value: 'error' },
];

function statusBadge(status: string) {
  const map: Record<string, { tone: Tone; label: string; pulse?: boolean }> = {
    running:     { tone: 'blue',  label: 'Running' },
    analyzing:   { tone: 'blue',  label: 'Analyzing', pulse: true },
    summarizing: { tone: 'blue',  label: 'Summarizing', pulse: true },
    pending:     { tone: 'zinc',  label: 'Pending' },
    complete:    { tone: 'green', label: 'Complete' },
    completed:   { tone: 'green', label: 'Complete' },
    analyzed:    { tone: 'green', label: 'Analyzed' },
    resolved:    { tone: 'green', label: 'Resolved' },
    error:       { tone: 'red',   label: 'Error' },
    idle:        { tone: 'zinc',  label: 'Idle' },
  };
  const s = map[status] || map.idle;
  return <Tag tone={s.tone} dot pulse={s.pulse}>{s.label}</Tag>;
}

function timeAgo(iso: string): string {
  const diff = Date.now() - new Date(iso).getTime();
  const mins = Math.floor(diff / 60000);
  if (mins < 1) return 'just now';
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

export default function FleetTab({ period }: { period: Period }) {
  const [statusFilter, setStatusFilter] = useState('');
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const timeRange = period;

  const { data: summary, isLoading: summaryLoading } = useQuery<FleetSummary>(
    `/api/monitor/fleet/summary?time_range=${timeRange}`,
    jsonFetcher,
    { staleTime: 30_000 },
  );

  const fleetUrl = `/api/monitor/fleet?time_range=${timeRange}${statusFilter ? `&status=${statusFilter}` : ''}`;
  const { data: runs, isLoading: runsLoading } = useQuery<FleetRun[]>(
    fleetUrl,
    jsonFetcher,
    { staleTime: 15_000 },
  );

  const toggleExpand = useCallback((id: string) => {
    setExpandedId(prev => prev === id ? null : id);
  }, []);

  const { sort, toggle } = useTableSort();
  // No sort chosen: the order the server sends, newest first.
  const rows = sortRows(runs ?? [], sort, {
    run: r => r.alert_title || r.alert_service || '',
    source: r => r.source_type || '',
    severity: r => SEVERITY_RANK[r.severity ?? ''] ?? 0,
    status: r => r.aurora_status || '',
    duration: r => r.duration_seconds ?? -1,
    started: r => new Date(r.started_at).getTime(),
  });

  return (
    <div className="space-y-6">
      {/* Summary cards */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-3">
        {summaryLoading ? (
          Array.from({ length: 5 }).map((_, i) => <StatCardSkeleton key={i} />)
        ) : summary ? (
          <>
            <StatCard label="Total Runs" value={String(summary.total_agent_runs)} icon={Activity} />
            <StatCard label="Active" value={String(summary.active_count)} icon={Loader2} sub="currently running" />
            <StatCard label="Completed" value={String(summary.completed_count)} icon={CheckCircle2} />
            <StatCard label="Errors" value={String(summary.error_count)} icon={XCircle} />
            <StatCard label="Avg RCA Time" value={formatDuration(summary.avg_rca_duration_seconds)} icon={Clock} sub={summary.critical_count > 0 ? `${summary.critical_count} critical` : undefined} />
          </>
        ) : null}
      </div>

      {/* Agent Runs: an open list, not a panel */}
      <div>
        <div className="mb-3 flex items-center justify-between gap-4">
          <h3 className="flex items-center gap-2 text-sm font-medium text-zinc-300">
            Agent Runs
            {runsLoading && <Loader2 className="h-3.5 w-3.5 animate-spin text-zinc-600" />}
          </h3>
          <FilterPills options={STATUS_FILTERS} value={statusFilter} onChange={setStatusFilter} />
        </div>

        {!runs || runs.length === 0 ? (
          <EmptyState icon={Zap} message="No agent runs found for this period" hint="Runs appear when Aurora investigates incidents" />
        ) : (
          <List
            header={
              <ListHeader>
                <span className={COL.run}><SortHeader label="Run" sortKey="run" sort={sort} onToggle={toggle} /></span>
                <span className={COL.source}><SortHeader label="Source" sortKey="source" sort={sort} onToggle={toggle} /></span>
                <span className={COL.severity}><SortHeader label="Severity" sortKey="severity" natural="desc" sort={sort} onToggle={toggle} /></span>
                <span className={COL.status}><SortHeader label="Status" sortKey="status" sort={sort} onToggle={toggle} /></span>
                <span className={COL.duration}><SortHeader label="Duration" sortKey="duration" natural="desc" align="right" sort={sort} onToggle={toggle} /></span>
                <span className={COL.started}><SortHeader label="Started" sortKey="started" natural="desc" align="right" sort={sort} onToggle={toggle} /></span>
                <span className={COL.end} />
              </ListHeader>
            }
          >
            {rows.map(run => (
              <RunRow
                key={run.incident_id}
                run={run}
                expanded={expandedId === run.incident_id}
                onToggle={() => toggleExpand(run.incident_id)}
              />
            ))}
          </List>
        )}
      </div>
    </div>
  );
}

function trimSummary(summary: string): string {
  let text = summary;

  // Strip the "## Incident Report: ..." title line, also when written as bold text
  text = text.replace(/^(?:#{1,6}\s*|\*\*)\s*Incident Report[^\n]*\n*/i, '');

  // Strip metadata lines like "**Triggered:** ... | **Severity:** ..." (all occurrences)
  text = text.replace(/^\*\*(?:Triggered|Incident Date|Severity|Source)[^\n]*\n*/gim, '');

  // Strip leading/trailing horizontal rules
  text = text.replace(/^---\s*\n*/gm, '');

  // Strip "## Suggested Next Steps" and everything after
  const nextStepsIdx = text.search(/\n*##\s*Suggested Next Steps/i);
  if (nextStepsIdx !== -1) text = text.slice(0, nextStepsIdx);

  return text.trim();
}

/** The summary as one plain line for a list row: no headings, no markdown marks. */
function summarySnippet(summary: string): string {
  return trimSummary(summary)
    .split('\n')
    // Headings are structure, not content: "## What Happened", or a line that is only bold text.
    .filter(line => !/^\s*#{1,6}\s/.test(line) && !/^\s*\*\*[^*]+\*\*:?\s*$/.test(line))
    .map(line => line.replace(/^\s*(?:[-*>]|\d+\.)\s+/, ''))  // list and quote markers
    .join(' ')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')            // [text](url) -> text
    .replace(/(\*\*|__|`)/g, '')                          // bold and code marks
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, 240);
}

function RunRow({ run, expanded, onToggle }: { run: FleetRun; expanded: boolean; onToggle: () => void }) {
  const fixes = run.fix_titles?.split(' | ').filter(Boolean) ?? [];
  const diagnostics = run.diagnostic_titles?.split(' | ').filter(Boolean) ?? [];
  const mitigations = run.mitigation_titles?.split(' | ').filter(Boolean) ?? [];
  const snippet = run.aurora_summary ? summarySnippet(run.aurora_summary) : '';
  const Chevron = expanded ? ChevronDown : ChevronRight;

  return (
    <div>
      {/* Main row */}
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={expanded}
        className={`${LIST_ROW} ${LIST_ROW_HOVER} w-full text-left`}
      >
        <RowText
          className={COL.run}
          title={run.alert_title || run.alert_service || 'Untitled incident'}
          snippet={snippet || undefined}
        />
        <span className={`${COL.source} truncate text-zinc-500`}>{run.source_type}</span>
        <span className={COL.severity}>{run.severity && <SeverityTag severity={run.severity} />}</span>
        <span className={COL.status}>{statusBadge(run.aurora_status)}</span>
        <span className={`${COL.duration} text-xs tabular-nums text-zinc-500`}>
          {run.duration_seconds != null && formatDuration(run.duration_seconds)}
        </span>
        <span className={`${COL.started} text-xs tabular-nums text-zinc-500`}>{timeAgo(run.started_at)}</span>
        <span className={COL.end}><Chevron className="h-4 w-4 text-zinc-600" /></span>
      </button>

      {/* Expanded section */}
      {expanded && (
        <div className="space-y-3 border-t border-zinc-800/60 px-2 pb-5 pt-4">
          {/* What the row leaves out: where it came from and what Aurora suggests. */}
          <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-zinc-500">
            {run.alert_service && <span className="text-zinc-400">{run.alert_service}</span>}
            {(run.correlated_alert_count ?? 0) > 1 && <span>{run.correlated_alert_count} alerts</span>}
            {run.suggestion_count > 0 && (
              <span className="flex items-center gap-1 text-amber-400/80">
                <Lightbulb className="h-3 w-3" />
                {run.suggestion_count} {run.suggestion_count === 1 ? 'suggestion' : 'suggestions'}
              </span>
            )}
          </p>
          {/* Resolution / Summary */}
          {run.aurora_summary && trimSummary(run.aurora_summary) && (
            <div className="rounded-lg bg-zinc-900/60 border border-zinc-800/50 p-3">
              <div className="flex items-center gap-1.5 mb-2">
                <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500/70" />
                <span className="text-xs font-medium text-zinc-400 uppercase tracking-wider">Resolution Summary</span>
              </div>
              <MarkdownRenderer content={trimSummary(run.aurora_summary)} className="text-sm leading-relaxed text-zinc-300" />
            </div>
          )}

          {/* Suggested Fixes */}
          {fixes.length > 0 && (
            <SuggestionBlock
              icon={Lightbulb}
              iconColor="text-amber-400/70"
              label="Suggested Fixes"
              items={fixes}
            />
          )}

          {/* Diagnostic Steps */}
          {diagnostics.length > 0 && (
            <SuggestionBlock
              icon={Search}
              iconColor="text-blue-400/70"
              label="Diagnostic Steps"
              items={diagnostics}
            />
          )}

          {/* Mitigations */}
          {mitigations.length > 0 && (
            <SuggestionBlock
              icon={Shield}
              iconColor="text-emerald-400/70"
              label="Mitigations"
              items={mitigations}
            />
          )}

          {/* Activity timeline */}
          <ActivitySection incidentId={run.incident_id} />

          {/* Link to incident */}
          <a
            href={`/incidents?id=${run.incident_id}`}
            className="inline-flex items-center gap-1.5 text-xs text-blue-400/80 hover:text-blue-400 transition-colors"
          >
            <ExternalLink className="h-3 w-3" />
            View full incident
          </a>
        </div>
      )}
    </div>
  );
}

function ActivitySection({ incidentId }: { incidentId: string }) {
  const { data: events, isLoading } = useQuery<ActivityEvent[]>(
    `/api/monitor/fleet/${incidentId}/activity`,
    (key, signal) => fetch(key, { credentials: 'include', signal }).then(r => {
      if (!r.ok) throw new Error(`${r.status}`);
      return r.json();
    }),
    { staleTime: 15_000 },
  );

  if (isLoading) {
    return (
      <div className="flex items-center gap-2 text-zinc-500 text-xs py-2">
        <Loader2 className="h-3 w-3 animate-spin" /> Loading activity...
      </div>
    );
  }

  if (!events?.length) return null;

  const toolEvents = events.filter(e => e.event_type === 'execution_step' || e.event_type === 'citation');
  const display = toolEvents.length > 0 ? toolEvents.slice(-12) : events.slice(-8);

  return (
    <div className="rounded-lg bg-zinc-900/60 border border-zinc-800/50 p-3">
      <div className="flex items-center gap-1.5 mb-2">
        <Activity className="h-3.5 w-3.5 text-blue-400/70" />
        <span className="text-xs font-medium text-zinc-400 uppercase tracking-wider">
          Tool Activity
          <span className="text-zinc-600 font-normal ml-1">({events.length} events)</span>
        </span>
      </div>
      <div className="space-y-1 max-h-48 overflow-y-auto">
        {display.map((evt, i) => (
          <div key={i} className="flex items-center gap-2.5 text-xs group">
            <span className="text-zinc-600 w-14 shrink-0 text-right" style={{ fontVariantNumeric: 'tabular-nums' }}>
              {evt.event_time
                ? new Date(evt.event_time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
                : '—'}
            </span>
            <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${
              evt.status === 'error' ? 'bg-red-400'
              : evt.status === 'success' || evt.status === 'complete' ? 'bg-emerald-400'
              : 'bg-zinc-500'
            }`} />
            <span className="text-zinc-300 font-mono truncate">{evt.label}</span>
            {evt.duration_ms != null && (
              <span className="text-zinc-600 shrink-0">{evt.duration_ms}ms</span>
            )}
            {evt.error_message && (
              <span className="text-red-400/80 flex items-center gap-1 truncate">
                <AlertTriangle className="h-3 w-3 shrink-0" /> {evt.error_message.slice(0, 60)}
              </span>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}

function SuggestionBlock({ icon: Icon, iconColor, label, items }: {
  icon: React.ComponentType<{ className?: string }>;
  iconColor: string;
  label: string;
  items: string[];
}) {
  return (
    <div className="rounded-lg bg-zinc-900/60 border border-zinc-800/50 p-3">
      <div className="flex items-center gap-1.5 mb-2">
        <Icon className={`h-3.5 w-3.5 ${iconColor}`} />
        <span className="text-xs font-medium text-zinc-400 uppercase tracking-wider">
          {label}
          <span className="text-zinc-600 font-normal ml-1">({items.length})</span>
        </span>
      </div>
      <div className="space-y-1">
        {items.map((title, i) => (
          <div key={i} className="flex items-start gap-2 text-sm text-zinc-300">
            <span className="text-zinc-600 mt-0.5">→</span>
            <span>{title}</span>
          </div>
        ))}
      </div>
    </div>
  );
}