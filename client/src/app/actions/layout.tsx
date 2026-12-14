'use client';

import type { ReactNode } from 'react';
import { notFound } from 'next/navigation';
import { useMonitoringVersion } from '@/hooks/useDetectionEnabled';

// The Actions page belongs to legacy Monitoring (MONITORING_VERSION=legacy). On the
// other versions a monitor is an Action shown on the Monitoring page, and there is
// no page here.
export default function ActionsLayout({ children }: { readonly children: ReactNode }) {
  const version = useMonitoringVersion();
  if (version === undefined) return null;
  if (version !== 'legacy') notFound();
  return <>{children}</>;
}
