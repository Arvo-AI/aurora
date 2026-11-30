'use client';

import type { ReactNode } from 'react';
import Link from 'next/link';
import { AlertTriangle, CheckCircle2, ChevronRight, Clock, Loader2, Repeat } from 'lucide-react';
import { Incident } from '@/lib/services/incidents';
import { LIST_ROW, LIST_ROW_HOVER } from '@/components/ui/list';
import { SeverityTag } from '@/components/ui/tag';
import { formatAge } from '@/lib/utils/time-format';
import { COL, groupStatus, StatusTag } from './list-columns';
import {
  IncidentGroup,
  isInvestigating,
  isNotInvestigatedYet,
  isStalled,
  lastFire,
  occurrenceOrdinal,
  omittedGapIndex,
} from '@/lib/incident-grouping';
import ExpandablePanel, { ExpandChevron } from './ExpandablePanel';

interface IncidentGroupRowProps {
  group: IncidentGroup;
  expanded: boolean;
  onToggle: () => void;
}

function formatFireTime(incident: Incident): string {
  const fired = new Date(lastFire(incident));
  const sameDay = fired.toDateString() === new Date().toDateString();
  return sameDay
    ? fired.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
    : fired.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

function OccurrenceStatusIcon({ incident, now }: Readonly<{ incident: Incident; now: number }>) {
  if (isNotInvestigatedYet(incident)) {
    return <Clock className="h-3.5 w-3.5 text-muted-foreground" aria-label="Not investigated yet" />;
  }
  if (isStalled(incident, now)) {
    return <AlertTriangle className="h-3.5 w-3.5 text-red-400" aria-label="Investigation stalled" />;
  }
  if (isInvestigating(incident) || incident.status === 'investigating') {
    return <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" aria-label="Investigating" />;
  }
  return <CheckCircle2 className="h-3.5 w-3.5 text-muted-foreground" aria-label="Analyzed" />;
}

/**
 * One row per recurrence group on /incidents. The row links to the anchor;
 * the chevron expands the chronological occurrence list without navigating.
 */
export default function IncidentGroupRow({ group, expanded, onToggle }: Readonly<IncidentGroupRowProps>) {
  const { anchor } = group;
  const now = Date.now();
  // Severity is typed as a closed union but the API can still send 'unknown'.
  const severity: string = anchor.alert.severity;
  const showSeverity = (severity && severity !== 'unknown') || anchor.status === 'analyzed';
  // Members the server cut are the oldest on the fire timeline, so the "not
  // shown" row goes just before the oldest loaded member and later ordinals
  // skip the cut ones (both computed by the grouping helper).
  const gapIndex = omittedGapIndex(group);
  const notShownRow = (
    <Link
      key="not-shown"
      href={`/incidents/${anchor.id}`}
      className="flex items-center gap-3 px-2 py-1.5 rounded-md text-sm text-zinc-500 hover:bg-zinc-800/60 transition-colors"
    >
      <span className="flex-1 min-w-0 truncate">
        {group.notLoaded} {group.notLoaded === 1 ? 'occurrence' : 'occurrences'} not shown here · open the incident for the full list
      </span>
      <ChevronRight className="h-4 w-4" />
    </Link>
  );
  const rows: ReactNode[] = [];
  group.occurrences.forEach((occurrence, index) => {
    if (index === gapIndex) rows.push(notShownRow);
    const ordinal = occurrenceOrdinal(group, index);
    rows.push(
      <Link
        key={occurrence.id}
        href={`/incidents/${occurrence.id}`}
        className="flex items-center gap-3 px-2 py-1.5 rounded-md text-sm text-zinc-300 hover:bg-zinc-800/60 transition-colors"
      >
        <span className="w-32 shrink-0 tabular-nums text-muted-foreground whitespace-nowrap">{formatFireTime(occurrence)}</span>
        <span className="flex-1 min-w-0 truncate">
          occurrence {ordinal}
          {ordinal === 1 && <span className="text-muted-foreground"> · first</span>}
        </span>
        <OccurrenceStatusIcon incident={occurrence} now={now} />
        <ChevronRight className="h-4 w-4 text-muted-foreground" />
      </Link>,
    );
  });
  if (gapIndex === group.occurrences.length) rows.push(notShownRow);

  return (
    <div>
      {/* The link fills the row so the whole of it (bar the chevron) navigates, like a single incident's row. */}
      <div className={`flex items-center ${LIST_ROW_HOVER}`}>
        <Link
          href={`/incidents/${anchor.id}`}
          aria-label={`View incident: ${anchor.alert.title}`}
          className={`${LIST_ROW} min-w-0 flex-1 pr-0`}
        >
          <span className={`${COL.title} truncate font-medium text-zinc-100`}>{anchor.alert.title}</span>
          <span className={`${COL.service} truncate text-zinc-500`}>
            {anchor.alert.service !== 'unknown' && anchor.alert.service}
          </span>
          <span className={COL.severity}>{showSeverity && <SeverityTag severity={anchor.alert.severity} />}</span>
          <span className={COL.status}><StatusTag status={groupStatus(group, now)} /></span>
          {/* No "N related" here: correlatedAlertCount is the old correlator's counter and
              folds bump it, so it would double as a second occurrence count (design doc:
              do not show it on the group header). */}
          <span className={`${COL.alerts} text-xs text-zinc-500`}>
            <span className="flex items-center gap-1">
              <Repeat className="h-3 w-3" />
              fired {group.occurrenceCount} times
            </span>
          </span>
          {/* Time since the newest fire. */}
          <span className={`${COL.fired} text-xs tabular-nums text-zinc-500`} title={new Date(group.lastFiredAt).toLocaleString()}>
            {formatAge(group.lastFiredAt)}
          </span>
        </Link>

        {/* Same place and width as a single row's chevron, so the columns line up. */}
        <span className={`${COL.end} ml-3 mr-2`}>
          <button
            type="button"
            aria-expanded={expanded}
            aria-label={expanded ? 'Hide occurrences' : 'Show occurrences'}
            onClick={onToggle}
            className={`rounded p-1.5 transition-colors ${expanded ? 'bg-zinc-700/60' : 'hover:bg-zinc-700/60'}`}
          >
            <ExpandChevron open={expanded} className="text-zinc-500" />
          </button>
        </span>
      </div>

      <ExpandablePanel open={expanded} contentClassName="space-y-0.5 border-t border-zinc-800/60 py-2 pl-6 pr-2">
        {rows}
      </ExpandablePanel>
    </div>
  );
}
