'use client';

import { lazy, Suspense, useState } from 'react';
import { useUrlParam } from '@/hooks/useUrlParam';
import { ShieldCheck, BookOpen, MessagesSquare, DollarSign, ToggleRight } from 'lucide-react';
import { CHAT_AUDIT_KEY, type ChatAuditSetting } from '@/hooks/useCanAuditChats';
import { useAuth } from '@/hooks/useAuthHooks';
import { isAdmin } from '@/lib/roles';
import { jsonFetcher, useQuery } from '@/lib/query';
import { FilterBar, PageHeader, PageShell, TabBar } from '@/components/page/PageShell';
import type { Period } from './components/charts';
import AuditTab from './components/audit-tab';
import ArtifactsTab from './components/artifacts-tab';
import ChatsTab from './components/chats-tab';
import FeaturesTab from './components/features-tab';
import { PeriodFilter } from './components/audit-controls';

// The charts are heavy and only admins open them: loaded when the tab is.
const UsageTab = lazy(() => import('./components/usage-tab'));

const TABS = [
  // Everyone has History: their own chats, or every chat for those who may audit them.
  { id: 'chats', label: 'History', icon: MessagesSquare },
  { id: 'memory', label: 'Memory', icon: BookOpen },
  { id: 'audit', label: 'Audit Log', icon: ShieldCheck },
  // LLM usage and cost. It was a section of Settings; it is something you read, like the tabs beside it.
  { id: 'usage', label: 'Usage', icon: DollarSign, adminOnly: true },
  // Every feature that can be turned on or off, in one list. Admins only, like Usage.
  { id: 'features', label: 'Features', icon: ToggleRight, adminOnly: true },
] as const;

type TabId = typeof TABS[number]['id'];

export default function MonitorPage() {
  // In the URL (?tab=chats) so a link can open a tab, e.g. ?tab=memory&q=runbook.
  // No tab in the URL, or one that no longer exists (?tab=fleet), opens the first tab.
  const [tabParam, setTab, urlRead] = useUrlParam('tab', '');
  const [period, setPeriod] = useState<Period>('30d');
  // History lists every user's chats for people the org's conversation-audit
  // setting allows, and only their own chats for everyone else (the backend
  // enforces both).
  const { data: audit, isLoading: auditLoading } = useQuery<ChatAuditSetting>(
    CHAT_AUDIT_KEY, jsonFetcher, { staleTime: 60_000 },
  );
  const canAudit = audit?.allowed === true;
  // Usage shows what the organization spends: admins only, as it was in Settings.
  // Features is the organization's switches in one place: admins only too.
  const { role, isLoaded } = useAuth();
  // Signed in, but the account has no role: nothing on this page is theirs to see.
  const noRole = isLoaded && role === null;
  const admin = isAdmin(role);
  const tabs = TABS.filter(t => (!('auditOnly' in t && t.auditOnly) || canAudit) && (!('adminOnly' in t && t.adminOnly) || admin));
  // History is the first tab for those who have it. Until the URL has been read
  // and we know whether this person has it, no tab is selected, so the page does
  // not open on one tab and jump to another.
  // The Memory tab used to be called Artifacts: old links to it still open it.
  const wanted = tabParam === 'artifacts' ? 'memory' : tabParam;
  const chosen = tabs.find(t => t.id === wanted)?.id;
  // Nothing is chosen before the session is read either: a link to a tab would
  // otherwise mount it, and load its data, for an account that turns out to have no role.
  const known = urlRead && isLoaded && (chosen !== undefined || ((audit !== undefined || !auditLoading) && role !== null));
  // With no role no tab is chosen at all, so none of them loads anything.
  const tab: TabId | undefined = known && !noRole ? (chosen ?? tabs[0].id) : undefined;

  // A tab keeps its filters, search and sort in the URL, and they belong to that
  // tab. Left there on a switch, the next tab read them as its own: a search typed
  // on Memory filtered Features too. So a switch keeps nothing but the tab.
  const selectTab = (id: TabId) => {
    if (id === tab) return;
    const url = new URL(window.location.href);
    url.search = '';
    window.history.replaceState(window.history.state, '', url);
    setTab(id);
  };

  return (
    <PageShell>
      <PageHeader
        title="Activity"
        tabs={noRole ? undefined : <TabBar inline label="Activity" tabs={tabs} active={tab} onSelect={selectTab} />}
      />

      {noRole && <p className="py-12 text-center text-sm text-zinc-400">You don&apos;t have access to this page.</p>}

      {/* Tab content */}
      <div>
        {tab === 'chats' && <ChatsTab period={period} onPeriod={setPeriod} />}
        {tab === 'memory' && <ArtifactsTab />}
        {tab === 'audit' && <AuditTab period={period} onPeriod={setPeriod} />}
        {tab === 'features' && admin && <FeaturesTab />}
        {tab === 'usage' && admin && (
          <>
            <FilterBar>
              <PeriodFilter value={period} onChange={setPeriod} />
            </FilterBar>
            <Suspense fallback={<div className="py-12 text-center text-sm text-zinc-500">Loading...</div>}>
              <UsageTab period={period} />
            </Suspense>
          </>
        )}
      </div>
    </PageShell>
  );
}
