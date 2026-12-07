'use client';

import { useState } from 'react';
import { ArrowRight } from 'lucide-react';
import { useQuery, jsonFetcher } from '@/lib/query';
import { Switch } from '@/components/ui/switch';
import { ChartPanel, StatCard, formatCost, type Period } from './charts';
import {
  saveRoutingSettings, shortModel,
  type LearnedLine, type RoutingOverview,
} from '@/lib/services/model-routing';

const PERIOD_DAYS: Record<string, number> = { '24h': 1, '7d': 7, '30d': 30, '90d': 90 };

const STATUS: Record<LearnedLine['status'], { label: string; className: string }> = {
  concludes_alone: { label: 'Concludes alone', className: 'text-emerald-400 bg-emerald-400/10' },
  strong_concludes: { label: 'Strong model concludes', className: 'text-zinc-300 bg-zinc-700/40' },
  strong_only: { label: 'Taken off', className: 'text-amber-400 bg-amber-400/10' },
};

function alertKind(incidentClass: string): { source: string; title: string } {
  const split = incidentClass.indexOf(':');
  if (split < 0) return { source: '', title: incidentClass };
  return { source: incidentClass.slice(0, split), title: incidentClass.slice(split + 1) };
}

export default function ModelRoutingPanel({ period }: Readonly<{ period: Period }>) {
  const days = PERIOD_DAYS[period] ?? 30;
  const { data, isLoading, mutate } = useQuery<RoutingOverview>(
    `/api/model-routing?days=${days}`, jsonFetcher, { staleTime: 30_000 },
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!data) {
    return isLoading ? <ChartPanel title="Model routing" loading><div className="h-16" /></ChartPanel> : null;
  }
  const { settings, tiers, summary, learned, projection } = data;
  const cheap = tiers.cheap.map(shortModel).join(', ');
  const canRoute = tiers.available;
  const baseline = shortModel(data.baselineModel);
  // Negative when the strong model is larger than the one RCA ran on before.
  const overspent = summary.saved < 0;

  const toggle = async (enabled: boolean) => {
    setSaving(true);
    setError(null);
    const result = await saveRoutingSettings({ enabled });
    if (!result.ok) setError(result.error ?? 'Could not save');
    await mutate();
    setSaving(false);
  };

  return (
    <ChartPanel
      title="Model routing"
      subtitle="Alert investigations: a cheap model gathers the evidence, the strong model writes the conclusion"
    >
      <div className="flex items-center justify-between gap-4 rounded-lg border border-zinc-800/80 bg-zinc-950/40 px-4 py-3">
        {canRoute ? (
          <div className="flex items-center gap-2 text-sm text-zinc-300 min-w-0">
            <span className="truncate"><span className="text-zinc-500">Gathers</span> {cheap}</span>
            <ArrowRight className="h-3.5 w-3.5 shrink-0 text-zinc-600" />
            <span className="truncate"><span className="text-zinc-500">Concludes</span> {shortModel(tiers.strong)}</span>
          </div>
        ) : (
          <p className="text-sm text-zinc-500">{tiers.unavailableReason}</p>
        )}
        <div className="flex items-center gap-3 shrink-0">
          {settings.locked && <span className="text-xs text-zinc-500">Set by the operator</span>}
          <Switch
            checked={settings.enabled && canRoute}
            disabled={saving || settings.locked || !canRoute}
            onCheckedChange={toggle}
            aria-label="Model routing"
          />
        </div>
      </div>
      {error && <p className="mt-2 text-xs text-red-400">{error}</p>}

      {projection && projection.investigations > 0 && canRoute && (
        <p className="mt-3 text-sm text-zinc-400">
          {projection.investigations} investigation{projection.investigations === 1 ? '' : 's'} in the last {data.days} days
          ran without routing and cost <span className="text-zinc-200">{formatCost(projection.actualCost)}</span>.
          {' '}Routed, about <span className="text-zinc-200">{formatCost(projection.routedCost)}</span>.
        </p>
      )}

      {summary.runs > 0 && (
        <div className="mt-4 grid grid-cols-2 lg:grid-cols-4 gap-3">
          <StatCard
            label={overspent ? 'Extra cost' : 'Saved'}
            value={formatCost(Math.abs(summary.saved))}
            sub={overspent
              ? `${Math.abs(summary.savedPercent)}% over ${formatCost(summary.baselineCost)} on ${baseline} alone`
              : `${summary.savedPercent}% of ${formatCost(summary.baselineCost)} on ${baseline} alone`}
          />
          <StatCard label="Spent" value={formatCost(summary.actualCost)} sub={`${summary.routedRuns} routed investigations`} />
          <StatCard
            label="Drafts confirmed"
            value={`${summary.confirmedDrafts} of ${summary.reviewedDrafts}`}
            sub={`${summary.refinedDrafts} refined, ${summary.overturnedDrafts} overturned`}
          />
          <StatCard
            label="Concluded alone"
            value={String(summary.soloRuns)}
            sub={`${summary.rescues} taken over mid-run`}
          />
        </div>
      )}

      {learned.length > 0 && (
        <div className="mt-5">
          <h4 className="text-xs font-medium uppercase tracking-wider text-zinc-500 mb-2">Record by kind of alert</h4>
          <div className="overflow-x-auto rounded-lg border border-zinc-800/80">
            <table className="w-full text-sm">
              <thead>
                <tr className="text-left text-xs text-zinc-500 border-b border-zinc-800/80">
                  <th className="px-3 py-2 font-medium">Alert</th>
                  <th className="px-3 py-2 font-medium">Cheap model</th>
                  <th className="px-3 py-2 font-medium">Drafts that held</th>
                  <th className="px-3 py-2 font-medium">Now</th>
                  <th className="px-3 py-2 font-medium text-right">Saved</th>
                </tr>
              </thead>
              <tbody>
                {learned.slice(0, 25).map(line => {
                  const kind = alertKind(line.incidentClass);
                  const status = STATUS[line.status];
                  return (
                    <tr key={`${line.model}|${line.incidentClass}`} className="border-b border-zinc-800/50 last:border-0">
                      <td className="px-3 py-2 max-w-md">
                        <div className="truncate text-zinc-200" title={kind.title}>{kind.title}</div>
                        <div className="text-xs text-zinc-500">{kind.source} · {line.runs} investigation{line.runs === 1 ? '' : 's'}</div>
                      </td>
                      <td className="px-3 py-2 text-zinc-300 whitespace-nowrap">{shortModel(line.model)}</td>
                      <td className="px-3 py-2 text-zinc-300 whitespace-nowrap" style={{ fontVariantNumeric: 'tabular-nums' }}>
                        {line.scoredRuns > 0 ? `${line.held} of ${line.scoredRuns}` : 'Not reviewed yet'}
                      </td>
                      <td className="px-3 py-2 whitespace-nowrap">
                        <span className={`inline-block rounded px-2 py-0.5 text-xs ${status.className}`}>{status.label}</span>
                      </td>
                      <td className="px-3 py-2 text-right text-zinc-300 whitespace-nowrap" style={{ fontVariantNumeric: 'tabular-nums' }}>
                        {line.saved < 0 ? `-${formatCost(-line.saved)}` : formatCost(line.saved)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {summary.runs === 0 && settings.enabled && canRoute && (
        <p className="mt-3 text-xs text-zinc-500">No alert has been investigated with routing on in this period.</p>
      )}
    </ChartPanel>
  );
}
