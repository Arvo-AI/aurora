'use client';

import { Plug } from 'lucide-react';
import { HeaderLink, PageHeader, PageShell } from '@/components/page/PageShell';
import { TextRecipients } from '@/components/TextRecipients';

// The Text Messages connector's page: who gets texts, and its three switches.
// The same card is in Settings, so either place manages the same list.
export default function TextMessagesPage() {
  return (
    <PageShell>
      <PageHeader
        title="Text Messages"
        subtitle="The phone numbers Aurora texts about incidents, and that may text it questions."
        actions={<HeaderLink href="/connectors" icon={Plug}>Connectors</HeaderLink>}
      />
      <div className="max-w-3xl">
        <TextRecipients />
      </div>
    </PageShell>
  );
}
