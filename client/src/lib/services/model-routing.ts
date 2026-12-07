export type RoutingMode = 'strong_only' | 'gather_then_conclude' | 'cheap_solo';
export type RoutingVerdict = 'confirmed' | 'refined' | 'overturned';
export type RoutingFeedback = 'right' | 'wrong' | null;

export interface RoutingRun {
  id: number;
  incidentId: string | null;
  createdAt: string | null;
  incidentClass: string;
  mode: RoutingMode;
  audit: boolean;
  cheapModel: string | null;
  strongModel: string;
  /** The model this investigation would have run on with routing off. */
  baselineModel: string;
  reason: string | null;
  handoffReason: string | null;
  gatherSteps: number;
  concludeSteps: number;
  strongToolCalls: number;
  concludedBy: 'cheap' | 'strong' | null;
  verdict: RoutingVerdict | null;
  verdictNote: string | null;
  actualCost: number;
  baselineCost: number;
  feedback: RoutingFeedback;
}

export interface RoutingSettings {
  enabled: boolean;
  strongModel: string;
  cheapModels: string[];
  strongConclusionSeverities: string[];
  allowCheapSolo: boolean;
  auditRate: number;
  locked: boolean;
}

export interface LearnedLine {
  model: string;
  incidentClass: string;
  runs: number;
  scoredRuns: number;
  held: number;
  status: 'concludes_alone' | 'strong_concludes' | 'strong_only';
  lastRunAt: string | null;
  saved: number;
}

export interface RoutingOverview {
  settings: RoutingSettings;
  tiers: { strong: string; cheap: string[]; available: boolean; unavailableReason: string };
  selectableModels: string[];
  selectableStrongModels: string[];
  /** What RCA runs on with routing off. Savings are measured against it. */
  baselineModel: string;
  days: number;
  summary: {
    runs: number;
    routedRuns: number;
    actualCost: number;
    baselineCost: number;
    saved: number;
    savedPercent: number;
    reviewedDrafts: number;
    confirmedDrafts: number;
    refinedDrafts: number;
    overturnedDrafts: number;
    soloRuns: number;
    rescues: number;
  };
  /** Past investigations that ran without routing, repriced as if routed. */
  projection: { investigations: number; actualCost: number; routedCost: number } | null;
  learned: LearnedLine[];
  recentRuns: RoutingRun[];
}

export function shortModel(name: string | null | undefined): string {
  if (!name) return '';
  const tail = name.split('/').pop() ?? name;
  return tail.replace(/^(us|eu|apac|global)\.anthropic\./, '');
}

const HANDOFF_TEXT: Record<string, string> = {
  gather_complete: 'finished gathering',
  repeated_tool_call: 'was repeating the same call',
  tool_error_streak: 'kept hitting tool errors',
  cheap_model_error: 'failed mid-run',
  cheap_empty_answer: 'returned nothing',
  gather_step_budget: 'reached its step limit',
  gather_prompt_budget: 'reached its context limit',
};

/** One sentence saying which model did what in a run. */
export function describeRun(run: RoutingRun): string {
  const cheap = shortModel(run.cheapModel);
  const strong = shortModel(run.strongModel);
  if (run.mode === 'strong_only' || !run.cheapModel) return `${strong} ran the whole investigation.`;
  if (run.handoffReason === 'strong_model_error') {
    return `${cheap} ran the whole investigation. ${strong} was unavailable, so the conclusion was not reviewed.`;
  }
  if (run.concludedBy === 'cheap') return `${cheap} ran the whole investigation (${run.gatherSteps} steps).`;
  const why = HANDOFF_TEXT[run.handoffReason ?? ''] ?? 'handed over';
  const calls = run.strongToolCalls === 1 ? 'tool call' : 'tool calls';
  const extra = run.strongToolCalls > 0 ? ` after ${run.strongToolCalls} more ${calls}` : '';
  return `${cheap} gathered evidence for ${run.gatherSteps} steps and ${why}. ${strong} concluded${extra}.`;
}

export async function sendRunFeedback(runId: number, feedback: RoutingFeedback): Promise<boolean> {
  const response = await fetch(`/api/model-routing/runs/${runId}/feedback`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ feedback }),
  });
  return response.ok;
}

export async function saveRoutingSettings(patch: Partial<RoutingSettings>): Promise<{ ok: boolean; error?: string }> {
  const response = await fetch('/api/model-routing/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
  if (response.ok) return { ok: true };
  const payload = await response.json().catch(() => ({}));
  return { ok: false, error: payload.error || 'Could not save' };
}
