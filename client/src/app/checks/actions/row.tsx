'use client';

import type { Tone } from '@/components/ui/tag';
import type { Priority } from './types';

// What the badge shows is the monitor's health, in the words any monitor uses.
// Whether a firing monitor opens an incident is Aurora's call, said in a sentence.
export type Health = 'ok' | 'firing' | 'error' | 'stale' | 'pending' | 'paused' | 'retired';

export const HEALTH_LABEL: Record<Health, string> = {
  ok: 'OK', firing: 'Firing', error: 'Error', stale: 'Stale', pending: 'Pending', paused: 'Paused', retired: 'Retired',
};

export const HEALTH_TONES: Record<Health, Tone> = {
  ok: 'green', firing: 'red', error: 'amber', stale: 'orange', pending: 'zinc', paused: 'sky', retired: 'zinc',
};

// Sorted high to low, the monitors that need a look come first.
export const HEALTH_RANK: Record<Health, number> = { firing: 6, error: 5, stale: 4, paused: 3, pending: 2, ok: 1, retired: 0 };

export const PRIORITY_LABEL: Record<'any' | Priority, string> = {
  any: 'Any', critical: 'Critical', high: 'High', medium: 'Medium', low: 'Low',
};
export const PRIORITY_RANK: Record<string, number> = { critical: 4, high: 3, medium: 2, low: 1 };

/** Column widths: the header row and the rows use the same ones. */
export const COL = {
  monitor: 'min-w-0 flex-1',
  system: 'hidden w-44 shrink-0 sm:block',
  priority: 'w-[4.5rem] shrink-0',
  status: 'w-[4.5rem] shrink-0',
  // When it last ran, and right beside it the icon that runs it again.
  checked: 'w-36 shrink-0',
  end: 'flex w-7 shrink-0 justify-center',
} as const;

export function Field({ label, children }: { readonly label: string; readonly children: React.ReactNode }) {
  return (
    <div>
      <p className="text-[11px] uppercase tracking-wide text-zinc-600 mb-1">{label}</p>
      <div className="text-xs text-zinc-300">{children}</div>
    </div>
  );
}
