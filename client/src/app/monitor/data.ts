'use client';

import { useEffect, useState } from 'react';
import type { RunState } from './row';
import type { Check, ChecksResponse } from './types';

// What the Monitoring list and a monitor's own page both load, and how either runs a monitor.
// The code and the API call a monitor a "check". The page says "monitor".

export const CHECKS_KEY = '/api/detection/checks';

export async function checksFetcher(key: string, signal: AbortSignal): Promise<ChecksResponse> {
  const res = await fetch(key, { credentials: 'include', signal });
  if (!res.ok) throw new Error(`Failed to load monitors: ${res.status}`);
  const data = await res.json();
  return {
    enabled: data.enabled !== false,
    checks: data.checks || [],
    questions: data.questions || [],
    can_edit: Boolean(data.can_edit),
    describing: Boolean(data.describing),
    requests: data.requests || [],
  };
}

// A run someone asked for that has shown no result after this long is called late.
// Long enough for Run all: the worker takes the monitors a few at a time.
const RUN_LATE_MS = 180_000;

/**
 * Runs asked for with the cycle icon. One request, with one id or many. A monitor that
 * is paused or already running is left out. *checks* is the list as last loaded, and
 * *reload* asks for it again.
 */
export function useCheckRuns(checks: readonly Check[] | undefined, reload: () => void) {
  // The run count each monitor had when asked, and when.
  const [asked, setAsked] = useState<Record<string, { count: number; at: number }>>({});
  const [now, setNow] = useState(() => Date.now());
  const runStateOf = (check: Check): RunState => {
    const ask = asked[check.id];
    if (!ask || check.run_count !== ask.count) return 'idle';
    return now - ask.at > RUN_LATE_MS ? 'late' : 'running';
  };

  // A result came back: that run is no longer waited on.
  useEffect(() => {
    setNow(Date.now());
    setAsked((current) => {
      const left = Object.fromEntries(Object.entries(current).filter(([id, ask]) => {
        const check = checks?.find((c) => c.id === id);
        return check !== undefined && check.run_count === ask.count;
      }));
      return Object.keys(left).length === Object.keys(current).length ? current : left;
    });
  }, [checks]);

  const [runErrors, setRunErrors] = useState<Record<string, string>>({});
  const runnable = (c: Check) => c.state !== 'retired' && !c.paused_reason && runStateOf(c) !== 'running';
  const runThese = async (targets: readonly Check[]) => {
    const wanted = targets.filter(runnable);
    if (!wanted.length) return;
    const failed = (message: string) => setRunErrors((current) => ({
      ...current, ...Object.fromEntries(wanted.map((c) => [c.id, message])),
    }));
    setRunErrors((current) => Object.fromEntries(Object.entries(current).filter(([id]) => !wanted.some((c) => c.id === id))));
    try {
      const res = await fetch('/api/detection/checks/run', {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ids: wanted.map((c) => c.id) }),
      });
      if (!res.ok) {
        failed('could not run');
        return;
      }
      const queued: string[] = (await res.json()).queued ?? [];
      const at = Date.now();
      setAsked((current) => ({
        ...current,
        ...Object.fromEntries(wanted.filter((c) => queued.includes(c.id)).map((c) => [c.id, { count: c.run_count, at }])),
      }));
      setNow(at);
      reload();
    } catch {
      failed('could not run');
    }
  };

  return { runStateOf, runnable, runThese, runErrors };
}
