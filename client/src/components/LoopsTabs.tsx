'use client';

import Link from 'next/link';
import { useQuery } from '@/lib/query';
import { useDetectionEnabled } from '@/hooks/useDetectionEnabled';

// Loops is one page with two tabs, Monitoring (the checks Aurora runs by
// itself) and Actions: this is the heading both routes render. The routes stay
// separate so every existing link keeps working.

export const CHECKS_KEY = '/api/detection/checks';
export const ACTIONS_KEY = '/api/actions';

export interface ChecksResponse<C = unknown> {
  enabled: boolean;
  checks: C[];
  can_edit: boolean;
}

// The cache is keyed by URL, so the tab count and the Monitoring tab share one
// entry: both must store the same shape, which is why the page imports this.
export async function checksFetcher<C = unknown>(key: string, signal: AbortSignal): Promise<ChecksResponse<C>> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load checks: ${res.status}`);
  const data = await res.json();
  return { enabled: data.enabled !== false, checks: data.checks || [], can_edit: Boolean(data.can_edit) };
}

// Same shape the Actions tab stores under this key. The chat page stores the
// raw `{ actions }` body under it, so readers accept both.
async function actionsFetcher(key: string, signal: AbortSignal): Promise<unknown[]> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load actions: ${res.status}`);
  const data = await res.json();
  return data.actions || [];
}

type Tab = 'checks' | 'actions';

const HEADING = 'text-2xl font-bold';
const TAB = `${HEADING} flex items-baseline gap-2 pb-1 border-b-2`;

// Takes its space before the number is known, so a count arriving does not push
// the next tab sideways.
function Count({ value }: { readonly value: number | undefined }) {
  return (
    <span className="inline-block min-w-[2ch] text-xs font-medium text-zinc-500" style={{ fontVariantNumeric: 'tabular-nums' }}>
      {value}
    </span>
  );
}

export default function LoopsTabs({ active }: { readonly active: Tab }) {
  const detection = useDetectionEnabled();
  const detectionEnabled = detection === true;
  // Actions exist on every install; Monitoring only where detection is turned on.
  const showTabs = active === 'checks' || detection !== false;
  // Monitoring comes first. Until the install says whether it has it, the Actions
  // tab keeps its place, hidden, so "Actions" does not jump sideways when it appears.
  const holdPlace = active === 'actions' && detection === undefined;

  const { data: checksData } = useQuery<ChecksResponse>(
    detectionEnabled ? CHECKS_KEY : null,
    checksFetcher,
    { staleTime: 30_000, retryCount: 0 },
  );
  // Read on both tabs: listing actions is also what gives an org its built-in
  // ones, so someone who only ever opens Monitoring still gets them.
  const { data: actionsData } = useQuery<unknown[] | { actions?: unknown[] }>(
    showTabs ? ACTIONS_KEY : null,
    actionsFetcher,
    { staleTime: 30_000, retryCount: 0, revalidateOnEvents: ['actionsStateChanged'] },
  );

  if (!showTabs) return <h2 className={HEADING}>Actions</h2>;

  const actionsList = Array.isArray(actionsData) ? actionsData : actionsData?.actions;
  const tabs: { key: Tab; label: string; href: string; count: number | undefined }[] = [
    { key: 'checks', label: 'Monitoring', href: '/checks', count: checksData?.enabled ? checksData.checks.length : undefined },
    { key: 'actions', label: 'Actions', href: '/actions', count: actionsList?.length },
  ];

  return (
    <nav aria-label="Loops" className="flex items-baseline gap-6">
      {tabs.map((tab) =>
        tab.key === active ? (
          <h2 key={tab.key} aria-current="page" className={`${TAB} border-foreground`}>
            {tab.label}
            <Count value={tab.count} />
          </h2>
        ) : (
          <Link
            key={tab.key}
            href={tab.href}
            aria-hidden={holdPlace || undefined}
            tabIndex={holdPlace ? -1 : undefined}
            className={`${TAB} border-transparent text-muted-foreground hover:text-foreground transition-colors ${holdPlace ? 'invisible' : ''}`}
          >
            {tab.label}
            <Count value={tab.count} />
          </Link>
        ),
      )}
    </nav>
  );
}
