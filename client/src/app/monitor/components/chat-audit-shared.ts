import type { Tone } from '@/components/ui/tag';

export interface AuditLabels {
  sources: Record<string, string>;
  issues: Record<string, string>;
  statuses: Record<string, string>;
}

export const ISSUE_STYLES: Record<string, { text: string; badge: string; dot: string }> = {
  missing_permission: { text: 'text-amber-400', badge: 'bg-amber-500/10 text-amber-300', dot: 'bg-amber-400' },
  blocked_command: { text: 'text-violet-400', badge: 'bg-violet-500/10 text-violet-300', dot: 'bg-violet-400' },
  not_connected: { text: 'text-sky-400', badge: 'bg-sky-500/10 text-sky-300', dot: 'bg-sky-400' },
  timeout: { text: 'text-orange-400', badge: 'bg-orange-500/10 text-orange-300', dot: 'bg-orange-400' },
  unavailable: { text: 'text-rose-400', badge: 'bg-rose-500/10 text-rose-300', dot: 'bg-rose-400' },
  other: { text: 'text-zinc-400', badge: 'bg-zinc-700/40 text-zinc-300', dot: 'bg-zinc-400' },
};

export const SOURCE_STYLES: Record<string, string> = {
  web: 'bg-zinc-500/10 text-zinc-300',
  slack: 'bg-fuchsia-500/10 text-fuchsia-300',
  google_chat: 'bg-emerald-500/10 text-emerald-300',
  teams: 'bg-indigo-500/10 text-indigo-300',
  rca: 'bg-red-500/10 text-red-300',
  action: 'bg-cyan-500/10 text-cyan-300',
  scheduled: 'bg-teal-500/10 text-teal-300',
  background: 'bg-zinc-600/20 text-zinc-400',
};

// What the UI calls a source where it says it shorter than the API's label.
const SOURCE_LABELS: Record<string, string> = { rca: 'Incident' };

export function sourceLabel(labels: AuditLabels | undefined, source: string): string {
  return SOURCE_LABELS[source] ?? labels?.sources[source] ?? source;
}

// Sources the Source filter does not offer. Their chats are still listed under All.
export const UNFILTERED_SOURCES: ReadonlySet<string> = new Set(['action', 'web']);

/** The same sources as tones of the shared Tag. */
export const SOURCE_TONES: Record<string, Tone> = {
  web: 'zinc', slack: 'purple', google_chat: 'green', teams: 'indigo',
  rca: 'red', action: 'sky', scheduled: 'blue', background: 'zinc',
};

export const STATUS_STYLES: Record<string, string> = {
  completed: 'text-zinc-400',
  failed: 'text-red-400',
  in_progress: 'text-sky-400',
};

export function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return '—';
  return new Date(iso).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

// Fixed order and short labels for issue chips and badges; full labels come
// from the API (CATEGORY_LABELS) and are used for title/aria.
export const ISSUE_ORDER = [
  'missing_permission', 'blocked_command', 'not_connected', 'timeout', 'unavailable', 'other',
] as const;

export const ISSUE_SHORT: Record<string, string> = {
  missing_permission: 'Permission',
  blocked_command: 'Blocked',
  not_connected: 'Not connected',
  timeout: 'Timeout',
  unavailable: 'Unavailable',
  other: 'Other',
};

export interface IssueCount { category: string; label: string; calls: number; chats: number }

interface Attributed {
  /** The account whose access the run used, not always who started it. */
  user: { email: string | null; name: string | null };
  /** Nobody asked for this run: an alert, a schedule or an event started it. */
  started_by_aurora: boolean;
}

/** Who a chat is attributed to. */
export function ranBy({ user, started_by_aurora }: Attributed): string {
  return started_by_aurora ? 'Aurora' : user.name || user.email || '—';
}

/** Tooltip for the above: the person's email, or whose access Aurora used. */
export function accountTitle({ user, started_by_aurora }: Attributed): string | undefined {
  const account = user.email ?? user.name ?? undefined;
  return started_by_aurora && account ? `Used the access of ${account}` : account;
}
