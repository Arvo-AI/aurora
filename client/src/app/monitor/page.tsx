'use client';

import { useState } from 'react';
import { useUrlParam } from '@/hooks/useUrlParam';
import { Radar, HeartPulse, Timer, ShieldCheck, BookOpen, MessagesSquare } from 'lucide-react';
import { useCanAuditChats } from '@/hooks/useCanAuditChats';
import { PageHeader, PageShell, TabBar } from '@/components/page/PageShell';
import { PeriodSelector, type Period } from './components/charts';
import FleetTab from './components/fleet-tab';
import SreTab from './components/sre-tab';
import WaterfallTab from './components/waterfall-tab';
import AuditTab from './components/audit-tab';
import ArtifactsTab from './components/artifacts-tab';
import ChatsTab from './components/chats-tab';

const TABS = [
  { id: 'fleet', label: 'Fleet', icon: Radar },
  { id: 'sre', label: 'SRE Metrics', icon: HeartPulse },
  { id: 'waterfall', label: 'Execution', icon: Timer },
  { id: 'chats', label: 'Chat history', icon: MessagesSquare, auditOnly: true },
  { id: 'artifacts', label: 'Artifacts', icon: BookOpen },
  { id: 'audit', label: 'Audit Log', icon: ShieldCheck },
] as const;

type TabId = typeof TABS[number]['id'];

export default function MonitorPage() {
  // In the URL (?tab=chats) so a link can open a tab, e.g. ?tab=chats&view=tool-calls.
  const [tabParam, setTab] = useUrlParam('tab', 'fleet');
  const [period, setPeriod] = useState<Period>('30d');
  // Chat history lists every user's chats: shown only to people the org's
  // conversation-audit setting allows. The backend enforces the same rule.
  const canAudit = useCanAuditChats();
  const tabs = TABS.filter(t => !('auditOnly' in t && t.auditOnly) || canAudit);
  const tab: TabId = tabs.some(t => t.id === tabParam) ? (tabParam as TabId) : 'fleet';

  return (
    <PageShell>
      <PageHeader
        title="Activity"
        subtitle="Observability, cost tracking, and compliance"
        actions={<PeriodSelector value={period} onChange={setPeriod} />}
      />
      <TabBar label="Activity" tabs={tabs} active={tab} onSelect={setTab} />

      {/* Tab content */}
      <div>
        {tab === 'fleet' && <FleetTab period={period} />}
        {tab === 'sre' && <SreTab period={period} />}
        {tab === 'waterfall' && <WaterfallTab period={period} />}
        {tab === 'chats' && canAudit && <ChatsTab period={period} />}
        {tab === 'artifacts' && <ArtifactsTab />}
        {tab === 'audit' && <AuditTab period={period} />}
      </div>
    </PageShell>
  );
}
