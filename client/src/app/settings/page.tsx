'use client';

import { useState } from 'react';
import Link from 'next/link';
import { Building2, Shield, SlidersHorizontal, User } from 'lucide-react';
import { PageHeader, PageShell, TabBar } from '@/components/page/PageShell';
import { SETTING_BUTTON, SettingRow, SettingsSection } from '@/components/page/Settings';
import { ThemeSwitch } from '@/components/ui/theme-toggle';
import DynamicAlerting from '@/components/DynamicAlerting';
import { DiscoverySettings } from '@/components/DiscoverySettings';
import { OrgSettings } from '@/components/OrgSettings';
import { ProfileSettings } from '@/components/ProfileSettings';
import { RCASettings } from '@/components/RCASettings';
import { SecuritySettings } from '@/components/SecuritySettings';
import { MyTextNumbers } from '@/components/TextRecipients';
import { useUser } from '@/hooks/useAuthHooks';
import { useToast } from '@/hooks/use-toast';
import { useUrlParam } from '@/hooks/useUrlParam';
import { canWrite } from '@/lib/roles';
import { clearTerraformState } from '@/lib/services/userSettings';

// Settings as a page, in the same frame as Incidents, Monitoring and Activity.
// Four tabs, by who each is for: you, your organization, how Aurora behaves, and
// what it is allowed to run. Usage is under Activity; memory is Activity's Memory tab.
const TABS = [
  { id: 'account', label: 'Account', icon: User },
  { id: 'organization', label: 'Organization', icon: Building2 },
  { id: 'aurora', label: 'Aurora', icon: SlidersHorizontal },
  { id: 'security', label: 'Security', icon: Shield },
] as const;

type TabId = typeof TABS[number]['id'];

export default function SettingsPage() {
  // In the URL (?tab=security) so a link can open a tab.
  const [tabParam, setTab, urlRead] = useUrlParam('tab', 'account');
  const chosen = TABS.find(t => t.id === tabParam)?.id ?? 'account';
  // No tab is marked until the URL has been read, so a link does not flash Account first.
  const tab: TabId | undefined = urlRead ? chosen : undefined;

  return (
    <PageShell>
      <PageHeader title="Settings" tabs={<TabBar inline label="Settings" tabs={TABS} active={tab} onSelect={setTab} />} />

      {tab === 'account' && (
        <div className="max-w-3xl space-y-10">
          <ProfileSettings />
          <SettingsSection title="Text messages">
            <MyTextNumbers />
          </SettingsSection>
          <SettingsSection title="Appearance">
            <SettingRow label="Theme" description="Light, dark, or the same as your computer. Remembered on this device.">
              <ThemeSwitch />
            </SettingRow>
          </SettingsSection>
          <SettingsSection title="Legal">
            <SettingRow label="Terms of Service" description="Read our terms of service and usage agreement">
              <Link href="/terms" target="_blank" className={SETTING_BUTTON}>View terms</Link>
            </SettingRow>
          </SettingsSection>
        </div>
      )}

      {tab === 'organization' && (
        <div className="max-w-5xl">
          {/* Dynamic alerting is on the Aurora tab here. */}
          <OrgSettings showAlerting={false} />
        </div>
      )}

      {tab === 'aurora' && (
        <div className="max-w-3xl space-y-10">
          <DynamicAlerting />
          <RCASettings />
          <DiscoverySettings />
          <SettingsSection title="Maintenance">
            <TerraformStateRow />
          </SettingsSection>
        </div>
      )}

      {tab === 'security' && (
        <div className="max-w-5xl">
          <SecuritySettings />
        </div>
      )}
    </PageShell>
  );
}

/** Clear the local Terraform state. */
function TerraformStateRow() {
  const { user } = useUser();
  const { toast } = useToast();
  const [clearing, setClearing] = useState(false);

  if (!canWrite(user?.role)) {
    return <SettingRow label="Clear Terraform state" description="Terraform state management requires Editor or Admin role." />;
  }

  const clear = async () => {
    setClearing(true);
    try {
      const result = await clearTerraformState();
      if (result.success) toast({ title: 'Success', description: result.message });
      else toast({ title: 'Error', description: result.error || 'Failed to clear Terraform state', variant: 'destructive' });
    } catch {
      toast({ title: 'Error', description: 'Failed to clear Terraform state', variant: 'destructive' });
    } finally {
      setClearing(false);
    }
  };

  return (
    <SettingRow
      label="Clear Terraform state"
      description="Remove all local Terraform state files. This helps resolve state conflicts when switching cloud providers."
    >
      <button type="button" onClick={clear} disabled={clearing} className={SETTING_BUTTON}>
        {clearing ? 'Clearing...' : 'Clear state'}
      </button>
    </SettingRow>
  );
}
