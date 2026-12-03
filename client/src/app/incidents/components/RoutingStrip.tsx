'use client';

import { useState } from 'react';
import { Check, X } from 'lucide-react';
import { useQuery, jsonFetcher } from '@/lib/query';
import {
  describeRun, sendRunFeedback, shortModel,
  type RoutingFeedback, type RoutingRun, type RoutingVerdict,
} from '@/lib/services/model-routing';

const VERDICT_TEXT: Record<RoutingVerdict, string> = {
  confirmed: 'confirmed the draft',
  refined: 'refined the draft',
  overturned: 'overturned the draft',
};

function cost(n: number): string {
  return n >= 1 ? `$${n.toFixed(2)}` : `$${n.toFixed(3)}`;
}

/** Which model did what on this incident's investigation, and whether it was right. */
export default function RoutingStrip({ incidentId, canWrite }: Readonly<{ incidentId: string; canWrite: boolean }>) {
  const { data, mutate } = useQuery<{ run: RoutingRun | null }>(
    `/api/model-routing/incidents/${incidentId}`, jsonFetcher, { staleTime: 60_000 },
  );
  const [pending, setPending] = useState(false);
  const run = data?.run;
  if (!run || !run.concludedBy) return null;

  const rate = async (feedback: RoutingFeedback) => {
    setPending(true);
    await sendRunFeedback(run.id, run.feedback === feedback ? null : feedback);
    await mutate();
    setPending(false);
  };

  const saved = run.baselineCost - run.actualCost;
  const button = (value: 'right' | 'wrong', Icon: typeof Check, label: string, active: string) => (
    <button
      type="button"
      disabled={pending}
      onClick={() => rate(value)}
      aria-pressed={run.feedback === value}
      className={`inline-flex items-center gap-1 rounded border px-2 py-0.5 text-xs transition-colors disabled:opacity-50 ${
        run.feedback === value ? active : 'border-zinc-700 text-zinc-400 hover:text-zinc-200'
      }`}
    >
      <Icon className="h-3 w-3" />
      {label}
    </button>
  );

  return (
    <div className="mt-6 rounded-lg border border-zinc-800/80 bg-zinc-900/40 px-4 py-3 text-xs text-zinc-400">
      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
        <p className="min-w-0">
          <span className="text-zinc-300">{describeRun(run)}</span>
          {run.verdict && run.concludedBy === 'strong' && (
            <> {shortModel(run.strongModel)} {VERDICT_TEXT[run.verdict]}.</>
          )}
          {run.cheapModel && run.baselineCost > 0 && (
            <> Cost {cost(run.actualCost)}{saved > 0 ? `, about ${cost(run.baselineCost)} on ${shortModel(run.strongModel)} alone` : ''}.</>
          )}
        </p>
        {canWrite && (
          <div className="flex items-center gap-2 shrink-0">
            <span>Root cause right?</span>
            {button('right', Check, 'Yes', 'border-emerald-500/50 text-emerald-400')}
            {button('wrong', X, 'No', 'border-red-500/50 text-red-400')}
          </div>
        )}
      </div>
      {run.verdict && run.verdict !== 'confirmed' && run.verdictNote && (
        <p className="mt-1.5 text-zinc-500">{run.verdictNote}</p>
      )}
    </div>
  );
}
