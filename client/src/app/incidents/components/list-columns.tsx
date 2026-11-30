import { Tag, type Tone } from '@/components/ui/tag';
import { IncidentGroup, isGroupStalled, isNotInvestigatedYet } from '@/lib/incident-grouping';

/** Column widths: the header row and both kinds of incident row use the same ones. */
export const COL = {
  title: 'min-w-0 flex-1',
  service: 'hidden w-44 shrink-0 lg:block',
  severity: 'w-20 shrink-0',
  status: 'w-40 shrink-0',
  alerts: 'hidden w-28 shrink-0 md:block',
  fired: 'w-20 shrink-0 text-right',
  /** The chevron at the end of a row. */
  end: 'flex w-7 shrink-0 justify-center',
} as const;

export type RowStatus = 'stalled' | 'investigating' | 'waiting' | 'analyzed' | 'resolved';

const STATUS: Record<RowStatus, { label: string; tone: Tone; pulse?: boolean; rank: number }> = {
  stalled: { label: 'Stalled', tone: 'red', rank: 5 },
  investigating: { label: 'Investigating', tone: 'blue', pulse: true, rank: 4 },
  waiting: { label: 'Not investigated yet', tone: 'zinc', rank: 3 },
  analyzed: { label: 'Analyzed', tone: 'green', rank: 2 },
  resolved: { label: 'Resolved', tone: 'green', rank: 1 },
};

/** What a row says in its Status column. A standalone incident is a group of one. */
export function groupStatus(group: IncidentGroup, now: number): RowStatus {
  if (isGroupStalled(group, now)) return 'stalled';
  // Nothing in the group is being investigated: it waits for the org's budget.
  if (isNotInvestigatedYet(group.anchor) && !group.investigating) return 'waiting';
  if (group.section === 'investigating' || group.investigating) return 'investigating';
  return group.anchor.status === 'resolved' ? 'resolved' : 'analyzed';
}

/** Most urgent first when sorted high to low. */
export function statusRank(status: RowStatus): number {
  return STATUS[status].rank;
}

const SEVERITY_RANK: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1 };

export function severityRank(severity: string | null | undefined): number {
  return SEVERITY_RANK[severity ?? ''] ?? 0;
}

export function StatusTag({ status }: { readonly status: RowStatus }) {
  const s = STATUS[status];
  return <Tag tone={s.tone} dot pulse={s.pulse}>{s.label}</Tag>;
}
