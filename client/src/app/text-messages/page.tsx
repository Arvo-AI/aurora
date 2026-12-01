'use client';

import { Plug } from 'lucide-react';
import { HeaderLink, PageHeader, PageShell } from '@/components/page/PageShell';
import { TextRecipients } from '@/components/TextRecipients';

// The Text Messages connector's page: your phone numbers, for an admin everyone's,
// and the organization's two switches. The same card is in Settings, Aurora, and
// your own numbers are also under Settings, Account.
export default function TextMessagesPage() {
  return (
    <PageShell>
      <PageHeader
        title="Text Messages"
        subtitle="The phone numbers Aurora texts about incidents, and that may text it questions. Each belongs to one person."
        actions={<HeaderLink href="/connectors" icon={Plug}>Connectors</HeaderLink>}
      />
      <div className="max-w-3xl">
        <TextRecipients />
      </div>
    </PageShell>
  );
}
