'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { ChevronRight, Loader2, CheckCircle2, Link2, Plus, SquarePen } from 'lucide-react';
import { Incident } from '@/lib/services/incidents';
import { groupIncidents, IncidentGroup } from '@/lib/incident-grouping';
import { FilterBar, HeaderLink, PageHeader, PageShell } from '@/components/page/PageShell';
import { FilterPills, List, ListHeader, ListSearch, LIST_ROW, LIST_ROW_HOVER, SortHeader, SURFACE } from '@/components/ui/list';
import { SeverityTag } from '@/components/ui/tag';
import { sortRows, useTableSort } from '@/hooks/useTableSort';
import { useUrlParam } from '@/hooks/useUrlParam';
import { formatAge } from '@/lib/utils/time-format';
import IncidentGroupRow from './components/IncidentGroupRow';
import { COL, groupStatus, severityRank, statusRank, StatusTag } from './components/list-columns';
import { useConnectedAccounts } from '@/hooks/useConnectedAccounts';
import { connectorRegistry } from '@/components/connectors/ConnectorRegistry';
import { useQuery } from '@/lib/query';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from '@/components/ui/dialog';
import { useToast } from '@/hooks/use-toast';

const ALERT_CATEGORIES = new Set(['Monitoring', 'Incident Management']);

const ALERT_PROVIDERS = new Set([
  ...connectorRegistry
    .getAll()
    .filter(c => c.category && ALERT_CATEGORIES.has(c.category))
    .map(c => c.id),
  'aws',
]);

// SSE refetch coalescing: wait for a burst to settle, but never longer than MAX_WAIT.
const REFETCH_DEBOUNCE_MS = 300;
const REFETCH_MAX_WAIT_MS = 2000;

// The list's three filters. Each is one click, and each is kept in the URL so a
// filtered list can be linked to.
// No "Merged": the manual merge that produced those incidents was removed, and
// the list this page reads leaves them out.
const SECTIONS = ['investigating', 'analyzed'] as const;
type Section = typeof SECTIONS[number];
const STATUS_OPTIONS = ['all', ...SECTIONS] as const;
type StatusFilter = typeof STATUS_OPTIONS[number];
const STATUS_LABELS: Record<StatusFilter, string> = {
  all: 'All', investigating: 'Investigating', analyzed: 'Analyzed',
};

const SEVERITY_OPTIONS = ['any', 'critical', 'high', 'medium', 'low'] as const;
type SeverityFilter = typeof SEVERITY_OPTIONS[number];
const SEVERITY_LABELS: Record<SeverityFilter, string> = {
  any: 'Any', critical: 'Critical', high: 'High', medium: 'Medium', low: 'Low',
};

const DAY_MS = 24 * 60 * 60 * 1000;
// How recently the incident last fired.
const AGE_WINDOWS = { any: 0, '24h': DAY_MS, '7d': 7 * DAY_MS, '30d': 30 * DAY_MS } as const;
type AgeFilter = keyof typeof AGE_WINDOWS;
const AGE_LABELS: Record<AgeFilter, string> = { any: 'Any time', '24h': '24h', '7d': '7d', '30d': '30d' };

function oneOf<T extends string>(options: readonly T[], value: string, fallback: T): T {
  return (options as readonly string[]).includes(value) ? (value as T) : fallback;
}

interface IncidentsResponse { incidents: any[] }

const incidentsFetcher = async (key: string, signal: AbortSignal) => {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`incidents ${res.status}`);
  const data: IncidentsResponse = await res.json();
  return (data.incidents || []).map((inc: any): Incident => ({
    id: inc.id,
    alert: {
      source: inc.sourceType,
      sourceUrl: inc.alert?.sourceUrl || '',
      rawPayload: '',
      triggeredAt: inc.startedAt,
      title: inc.alert?.title || 'Unknown',
      severity: inc.severity,
      service: inc.alert?.service || 'unknown',
    },
    status: inc.status,
    auroraStatus: inc.auroraStatus || 'idle',
    summary: inc.summary || '',
    streamingThoughts: inc.streamingThoughts || [],
    suggestions: inc.suggestions || [],
    correlatedAlertCount: inc.correlatedAlertCount || 0,
    mergedIntoIncidentId: inc.mergedIntoIncidentId,
    mergedIntoTitle: inc.mergedIntoTitle,
    postMortem: inc.postMortem ?? undefined,
    startedAt: inc.startedAt,
    analyzedAt: inc.analyzedAt,
    alertFiredAt: inc.alertFiredAt,
    createdAt: inc.createdAt,
    updatedAt: inc.updatedAt,
    recurrenceOf: inc.recurrenceOf ?? null,
    occurrenceTotal: inc.occurrenceTotal,
    queueReason: inc.queueReason ?? null,
    rcaDispatchedAt: inc.rcaDispatchedAt ?? undefined,
  }));
};

export default function IncidentsPage() {
  const { providerIds, isLoading: isLoadingAccounts } = useConnectedAccounts();

  const isConnectedToIncidentPlatform = useMemo(
    () => providerIds.some(id => ALERT_PROVIDERS.has(id)),
    [providerIds],
  );

  // groups=1: the server completes every recurrence group touched by the page.
  const { data: incidents = [], isLoading, mutate } = useQuery<Incident[]>(
    '/api/incidents?groups=1',
    incidentsFetcher,
    { staleTime: 10_000, revalidateOnFocus: true },
  );

  const mutateRef = useRef(mutate);
  mutateRef.current = mutate;

  // Real-time updates via SSE — reconnects on stale connection detection
  useEffect(() => {
    let es: EventSource | null = null;

    // Coalesce bursts (a fold emits incident_update + recurrence_folded per
    // alert) into one refetch. Each mutate() aborts and restarts the request,
    // so under a sustained stream the deferral is capped at MAX_WAIT to let a
    // refetch land instead of resetting forever.
    let refetchTimer: ReturnType<typeof setTimeout> | null = null;
    let firstPendingAt = 0;
    const scheduleRefetch = () => {
      const now = Date.now();
      if (!firstPendingAt) firstPendingAt = now;
      if (refetchTimer) clearTimeout(refetchTimer);
      const wait = Math.min(REFETCH_DEBOUNCE_MS, Math.max(0, firstPendingAt + REFETCH_MAX_WAIT_MS - now));
      refetchTimer = setTimeout(() => {
        refetchTimer = null;
        firstPendingAt = 0;
        mutateRef.current();
      }, wait);
    };

    const connect = () => {
      es?.close();
      es = new EventSource('/api/incidents/stream');
      // Every message on this stream (incident_update, alert_correlated,
      // recurrence_folded) changes what the list shows; keepalives are SSE
      // comments and never reach onmessage.
      es.onmessage = () => scheduleRefetch();
      es.onerror = () => { /* EventSource reconnects automatically */ };
    };

    const onStale = () => {
      connect();
      mutateRef.current();
    };

    connect();
    window.addEventListener('aurora:connection-stale', onStale);

    return () => {
      if (refetchTimer) clearTimeout(refetchTimer);
      es?.close();
      window.removeEventListener('aurora:connection-stale', onStale);
    };
  }, []);

  const [statusParam, setStatus] = useUrlParam('status', 'all');
  const [severityParam, setSeverity] = useUrlParam('severity', 'any');
  const [ageParam, setAge] = useUrlParam('age', 'any');
  const [query, setQuery] = useUrlParam('q', '');
  const { sort, toggle } = useTableSort();
  const status = oneOf(STATUS_OPTIONS, statusParam, 'all');
  const severity = oneOf(SEVERITY_OPTIONS, severityParam, 'any');
  const age = oneOf(Object.keys(AGE_WINDOWS) as AgeFilter[], ageParam, 'any');
  const filtered = status !== 'all' || severity !== 'any' || age !== 'any' || query !== '';
  const clearFilters = () => { setStatus('all'); setSeverity('any'); setAge('any'); setQuery(''); };

  const groups = useMemo(() => groupIncidents(incidents), [incidents]);
  // Search, severity and age narrow the list; the status counts are counts of what is left.
  const matching = useMemo(() => {
    const cutoff = AGE_WINDOWS[age] ? Date.now() - AGE_WINDOWS[age] : 0;
    const words = query.trim().toLowerCase();
    return groups.filter(g =>
      g.section !== 'merged'
      && (severity === 'any' || g.anchor.alert.severity === severity)
      && g.lastFiredAt >= cutoff
      && (!words || `${g.anchor.alert.title} ${g.anchor.alert.service}`.toLowerCase().includes(words)));
  }, [groups, severity, age, query]);
  const countOf = (section: Section) => matching.filter(g => g.section === section).length;

  const rows = useMemo(() => {
    const shown = matching.filter(g => status === 'all' || g.section === status);
    // The default order: what Aurora is investigating first, then the rest, newest first in each.
    if (!sort) return SECTIONS.flatMap(section => shown.filter(g => g.section === section));
    const now = Date.now();
    return sortRows(shown, sort, {
      incident: g => g.anchor.alert.title,
      service: g => (g.anchor.alert.service === 'unknown' ? '' : g.anchor.alert.service),
      severity: g => severityRank(g.anchor.alert.severity),
      status: g => statusRank(groupStatus(g, now)),
      alerts: alertCount,
      fired: g => g.lastFiredAt,
    });
  }, [matching, status, sort]);

  // Keyed by group (anchor) id so an SSE refetch never collapses an open row.
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const toggleExpanded = (groupId: string) =>
    setExpanded(prev => {
      const next = new Set(prev);
      if (next.has(groupId)) next.delete(groupId);
      else next.add(groupId);
      return next;
    });

  const renderGroup = (group: IncidentGroup) =>
    group.occurrenceCount === 1 ? (
      <IncidentRow key={group.id} group={group} />
    ) : (
      <IncidentGroupRow
        key={group.id}
        group={group}
        expanded={expanded.has(group.id)}
        onToggle={() => toggleExpanded(group.id)}
      />
    );

  const renderList = () => {
    if (incidents.length === 0) {
      return (
        <div className={`${SURFACE} py-12 text-center`}>
          {!isConnectedToIncidentPlatform && !isLoadingAccounts ? (
            <ConnectPlatformCTA />
          ) : (
            <>
              <CheckCircle2 className="h-10 w-10 mx-auto text-green-500 mb-3" />
              <p className="font-medium">All clear</p>
              <p className="text-sm text-muted-foreground">No incidents yet</p>
            </>
          )}
        </div>
      );
    }
    const header = (
      <ListHeader>
        <span className={COL.title}><SortHeader label="Incident" sortKey="incident" sort={sort} onToggle={toggle} /></span>
        <span className={COL.service}><SortHeader label="Service" sortKey="service" sort={sort} onToggle={toggle} /></span>
        <span className={COL.severity}><SortHeader label="Severity" sortKey="severity" natural="desc" sort={sort} onToggle={toggle} /></span>
        <span className={COL.status}><SortHeader label="Status" sortKey="status" natural="desc" sort={sort} onToggle={toggle} /></span>
        <span className={COL.alerts}><SortHeader label="Alerts" sortKey="alerts" natural="desc" sort={sort} onToggle={toggle} /></span>
        <span className={COL.fired}><SortHeader label="Last fired" sortKey="fired" natural="desc" align="right" sort={sort} onToggle={toggle} /></span>
        <span className={COL.end} />
      </ListHeader>
    );
    return (
      <>
        <List header={header}>{rows.map(renderGroup)}</List>
        {rows.length === 0 && (
          <div className="py-12 text-center">
            <p className="text-sm text-zinc-400">No incidents match these filters</p>
            <Button variant="outline" size="sm" className="mt-3" onClick={clearFilters}>Clear filters</Button>
          </div>
        )}
      </>
    );
  };

  return (
    <PageShell>
      <PageHeader
        title="Incidents"
        actions={
          <>
            <HeaderLink href="/chat" icon={SquarePen}>New chat</HeaderLink>
            {/* Opens chat with its RCA button already on: describing the problem and
                sending it opens the incident and starts the investigation. */}
            <HeaderLink href="/chat?rca=true" icon={Plus} primary>Declare incident</HeaderLink>
          </>
        }
      />

      {isLoading ? (
        <div className="flex justify-center py-12">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
        </div>
      ) : (
        <div>
          {incidents.length > 0 && !isConnectedToIncidentPlatform && !isLoadingAccounts && (
            <div className="mb-4"><DisconnectedBanner /></div>
          )}

          {incidents.length > 0 && (
            <FilterBar
              filtered={filtered} onClear={clearFilters}
              end={<ListSearch value={query} onChange={setQuery} label="Search incidents" />}
            >
              <FilterPills
                label="Status"
                value={status}
                onChange={setStatus}
                options={STATUS_OPTIONS.map(value => {
                  const count = value === 'all' ? matching.length : countOf(value);
                  // A status with nothing in it is not a choice: it would only show an empty list.
                  return { value, label: STATUS_LABELS[value], count, disabled: value !== 'all' && count === 0 };
                })}
              />
              <FilterPills
                label="Severity"
                value={severity}
                onChange={setSeverity}
                options={SEVERITY_OPTIONS.map(value => ({ value, label: SEVERITY_LABELS[value] }))}
              />
              <FilterPills
                label="Last fired"
                value={age}
                onChange={setAge}
                options={(Object.keys(AGE_WINDOWS) as AgeFilter[]).map(value => ({ value, label: AGE_LABELS[value] }))}
              />
            </FilterBar>
          )}

          {renderList()}
        </div>
      )}
    </PageShell>
  );
}

/** The number in the Alerts column: how often a repeating incident fired, or how many alerts relate to a single one. */
function alertCount(group: IncidentGroup): number {
  return group.occurrenceCount > 1 ? group.occurrenceCount : group.anchor.correlatedAlertCount || 0;
}

/** A standalone incident: a group of one. */
function IncidentRow({ group }: { readonly group: IncidentGroup }) {
  const incident = group.anchor;
  // Severity is typed as a closed union but the API can still send 'unknown'.
  const severity: string = incident.alert.severity;
  const showSeverity = (severity && severity !== 'unknown') || incident.status === 'analyzed';
  const related = alertCount(group);

  return (
    <Link
      href={`/incidents/${incident.id}`}
      aria-label={`View incident: ${incident.alert.title}`}
      className={`${LIST_ROW} ${LIST_ROW_HOVER}`}
    >
      <span className={`${COL.title} truncate font-medium text-zinc-100`}>{incident.alert.title}</span>
      <span className={`${COL.service} truncate text-zinc-500`}>
        {incident.alert.service !== 'unknown' && incident.alert.service}
      </span>
      {/* Empty while the severity is unknown during an investigation. */}
      <span className={COL.severity}>{showSeverity && <SeverityTag severity={incident.alert.severity} />}</span>
      <span className={COL.status}><StatusTag status={groupStatus(group, Date.now())} /></span>
      <span className={`${COL.alerts} text-xs text-zinc-500`}>
        {related > 0 && (
          <span className="flex items-center gap-1">
            <Link2 className="h-3 w-3" />
            {related} related
          </span>
        )}
      </span>
      <span className={`${COL.fired} text-xs tabular-nums text-zinc-500`} title={new Date(group.lastFiredAt).toLocaleString()}>
        {formatAge(group.lastFiredAt)}
      </span>
      <span className={COL.end}><ChevronRight className="h-4 w-4 text-zinc-600" /></span>
    </Link>
  );
}

function DisconnectedBanner() {
  return (
    <div className="flex items-center justify-between rounded-lg border border-dashed border-border px-4 py-3">
      <p className="text-sm text-muted-foreground">
        No alerting platform connected — new incidents won&apos;t come through.
      </p>
      <Link
        href="/connectors"
        className="text-sm font-medium text-foreground hover:underline whitespace-nowrap ml-4"
      >
        Connect →
      </Link>
    </div>
  );
}

const alertConnectors = connectorRegistry
  .getAll()
  .filter(c => c.category && ALERT_CATEGORIES.has(c.category) && c.path);

function ConnectPlatformCTA() {
  const [open, setOpen] = useState(false);
  const [suggestion, setSuggestion] = useState('');
  const { toast } = useToast();

  const handleSubmit = () => {
    if (!suggestion.trim()) return;
    const url = `https://github.com/Arvo-AI/aurora/issues/new?title=${encodeURIComponent(`Connector request: ${suggestion.trim()}`)}&labels=enhancement&body=${encodeURIComponent(`A user requested support for **${suggestion.trim()}** as a monitoring/incident platform connector.`)}`;
    window.open(url, '_blank');
    toast({ title: 'Request opened', description: `GitHub issue created for "${suggestion.trim()}"` });
    setSuggestion('');
    setOpen(false);
  };

  return (
    <div>
      <p className="font-medium mb-1">Connect a monitoring platform</p>
      <p className="text-sm text-muted-foreground mb-6">
        Pick one to start receiving alerts
      </p>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 max-w-lg mx-auto">
        {alertConnectors.map(c => (
          <Link
            key={c.id}
            href={c.path!}
            className="flex flex-col items-center gap-2 p-3 rounded-lg border border-border hover:border-primary/50 hover:bg-muted/50 transition-colors"
          >
            {c.iconPath ? (
              <div className={`p-1.5 rounded-md ${c.iconBgColor || 'bg-muted'}`}>
                <img src={c.iconPath} alt="" className="h-6 w-6 object-contain" />
              </div>
            ) : c.icon ? (
              <div className={`p-1.5 rounded-md ${c.iconBgColor || 'bg-muted'}`}>
                <c.icon className={`h-6 w-6 ${c.iconColor || 'text-foreground'}`} />
              </div>
            ) : null}
            <span className="text-xs font-medium">{c.name}</span>
          </Link>
        ))}
        <button
          onClick={() => setOpen(true)}
          className="flex flex-col items-center gap-2 p-3 rounded-lg border border-dashed border-border hover:border-primary/50 hover:bg-muted/50 transition-colors"
        >
          <div className="p-1.5 rounded-md bg-muted">
            <Plus className="h-6 w-6 text-muted-foreground" />
          </div>
          <span className="text-xs font-medium text-muted-foreground">Suggest</span>
        </button>
      </div>

      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>Suggest a platform</DialogTitle>
            <DialogDescription>
              What monitoring platform should we support next?
            </DialogDescription>
          </DialogHeader>
          <form
            onSubmit={e => { e.preventDefault(); handleSubmit(); }}
            className="flex gap-2"
          >
            <Input
              value={suggestion}
              onChange={e => setSuggestion(e.target.value)}
              placeholder="e.g. Prometheus, Zabbix…"
              autoFocus
            />
            <Button type="submit" disabled={!suggestion.trim()}>
              Submit
            </Button>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}
