'use client';

import { useState } from 'react';
import { useUrlParam } from '@/hooks/useUrlParam';
import { ShieldCheck, BookOpen, MessagesSquare } from 'lucide-react';
import { CHAT_AUDIT_KEY, type ChatAuditSetting } from '@/hooks/useCanAuditChats';
import { jsonFetcher, useQuery } from '@/lib/query';
import { PageHeader, PageShell, TabBar } from '@/components/page/PageShell';
import type { Period } from './components/charts';
import AuditTab from './components/audit-tab';
import ArtifactsTab from './components/artifacts-tab';
import ChatsTab from './components/chats-tab';

const TABS = [
  { id: 'chats', label: 'History', icon: MessagesSquare, auditOnly: true },
  { id: 'memory', label: 'Memory', icon: BookOpen },
  { id: 'audit', label: 'Audit Log', icon: ShieldCheck },
] as const;

type TabId = typeof TABS[number]['id'];

export default function MonitorPage() {
  // In the URL (?tab=chats) so a link can open a tab, e.g. ?tab=chats&view=tool-calls.
  // No tab in the URL, or one that no longer exists (?tab=fleet), opens the first tab.
  const [tabParam, setTab, urlRead] = useUrlParam('tab', '');
  const [period, setPeriod] = useState<Period>('30d');
  // History lists every user's chats: shown only to people the org's
  // conversation-audit setting allows. The backend enforces the same rule.
  const { data: audit, isLoading: auditLoading } = useQuery<ChatAuditSetting>(
    CHAT_AUDIT_KEY, jsonFetcher, { staleTime: 60_000 },
  );
  const canAudit = audit?.allowed === true;
  const tabs = TABS.filter(t => !('auditOnly' in t && t.auditOnly) || canAudit);
  // History is the first tab for those who have it. Until the URL has been read
  // and we know whether this person has it, no tab is selected, so the page does
  // not open on one tab and jump to another.
  // The Memory tab used to be called Artifacts: old links to it still open it.
  const wanted = tabParam === 'artifacts' ? 'memory' : tabParam;
  const chosen = tabs.find(t => t.id === wanted)?.id;
  const known = urlRead && (chosen !== undefined || audit !== undefined || !auditLoading);
  const tab: TabId | undefined = known ? (chosen ?? tabs[0].id) : undefined;

  return (
    <PageShell>
      <PageHeader title="Activity" tabs={<TabBar inline label="Activity" tabs={tabs} active={tab} onSelect={setTab} />} />

      {/* Tab content */}
      <div>
        {tab === 'chats' && canAudit && <ChatsTab period={period} onPeriod={setPeriod} />}
        {tab === 'memory' && <ArtifactsTab />}
        {tab === 'audit' && <AuditTab period={period} onPeriod={setPeriod} />}
      </div>
    </PageShell>
  );
}
