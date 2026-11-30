'use client';

import { Play, Radar } from 'lucide-react';
import { useQuery } from '@/lib/query';
import { useDetectionEnabled } from '@/hooks/useDetectionEnabled';
import { PageHeader, TabBar, type TabItem } from '@/components/page/PageShell';

// Loops is one page with two tabs, Monitoring (the checks Aurora runs by
// itself) and Actions: this is the title and tab bar both routes render. The
// routes stay separate so every existing link keeps working.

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

export default function LoopsHeader({ active }: { readonly active: Tab }) {
  const detection = useDetectionEnabled();
  const detectionEnabled = detection === true;
  // Actions exist on every install; Monitoring only where detection is turned on.
  const showTabs = active === 'checks' || detection !== false;
  // Monitoring comes first. Until the install says whether it has it, the tab
  // keeps its place, hidden, so "Actions" does not jump sideways when it appears.
  const holdPlace = active === 'actions' && detection === undefined;

  // On the Monitoring tab the page polls this same list, and the next poll is the
  // retry. On the Actions tab nothing polls it, so a dropped request is retried
  // here: otherwise the tab would stay without its count.
  const { data: checksData } = useQuery<ChecksResponse>(
    detectionEnabled ? CHECKS_KEY : null,
    checksFetcher,
    { staleTime: 30_000, retryCount: active === 'checks' ? 0 : 2 },
  );
  // Read on both tabs: listing actions is also what gives an org its built-in
  // ones, so someone who only ever opens Monitoring still gets them.
  const { data: actionsData } = useQuery<unknown[] | { actions?: unknown[] }>(
    showTabs ? ACTIONS_KEY : null,
    actionsFetcher,
    { staleTime: 30_000, retryCount: 2, revalidateOnEvents: ['actionsStateChanged'] },
  );

  const actionsList = Array.isArray(actionsData) ? actionsData : actionsData?.actions;
  const tabs: TabItem<Tab>[] = [
    {
      id: 'checks', label: 'Monitoring', icon: Radar, href: '/checks', placeholder: holdPlace,
      count: checksData?.enabled ? checksData.checks.length : undefined,
    },
    { id: 'actions', label: 'Actions', icon: Play, href: '/actions', count: actionsList?.length },
  ];

  return (
    <>
      <PageHeader title="Loops" />
      {showTabs && <TabBar label="Loops" tabs={tabs} active={active} counts />}
    </>
  );
}
