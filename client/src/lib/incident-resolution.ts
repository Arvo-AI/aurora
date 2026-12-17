// Whether an incident was resolved after the report on screen was written.
//
// The report is not rewritten when an incident resolves, so one written while
// the incident was open can still read as if it were. The incident page says
// so beside the report instead of changing its text.

export interface ResolutionTimes {
  status: string;
  resolvedAt?: string | null;
  summaryAt?: string | null;
}

/** The resolved time to show beside the report, or null when there is none. */
export function resolvedTime(incident: ResolutionTimes): string | null {
  if (incident.status !== 'resolved' || !incident.resolvedAt) return null;
  return Number.isNaN(new Date(incident.resolvedAt).getTime()) ? null : incident.resolvedAt;
}

/**
 * True when the report predates the resolution. False when either time is
 * missing: reports written before the report time was recorded have none, and
 * a guess would put the note on reports it does not apply to.
 */
export function resolvedAfterReport(incident: ResolutionTimes): boolean {
  const resolvedAt = resolvedTime(incident);
  if (!resolvedAt || !incident.summaryAt) return false;
  const written = new Date(incident.summaryAt).getTime();
  return !Number.isNaN(written) && new Date(resolvedAt).getTime() > written;
}
