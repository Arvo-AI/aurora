// A monitor in plain words, built from what the server stores about it. Nothing
// here asks a model: the title and the unit were written once, when the monitor
// was saved, and every sentence below is put together by code.

export type Unit = 'bytes' | 'percent' | 'count' | 'seconds' | 'milliseconds' | 'none';

export interface Assertion {
  expect: string;
  op: string;
  value: string | number | null;
}

export interface Described {
  assertion: Assertion;
  unit?: string | null;
  /** Absent for a viewer: a command's output can show more than a viewer may see elsewhere. */
  last_observed?: string | null;
  last_run_at: string | null;
  last_status: 'pass' | 'fail' | 'error' | null;
  interval_seconds: number;
  stale?: boolean;
}

// The server keeps at most this much of what a command printed.
const OBSERVED_MAX_CHARS = 500;
const TEXT_SHOWN = 60;

// One fixed locale: the page is prerendered, and the server's and the browser's must agree.
function round(n: number, digits: number): string {
  return n.toLocaleString('en-US', { maximumFractionDigits: digits });
}

function asNumber(value: unknown): number | null {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value !== 'string' || value.trim() === '') return null;
  const n = Number(value.trim());
  return Number.isFinite(n) ? n : null;
}

const BYTE_STEPS = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];

/** A number the way a person would say it: 18077794304 bytes is "18.1 GB". */
export function formatNumber(n: number, unit: string | null | undefined): string {
  const size = Math.abs(n);
  switch (unit) {
    case 'bytes': {
      let shown = size;
      let step = 0;
      while (shown >= 1000 && step < BYTE_STEPS.length - 1) {
        shown /= 1000;
        step += 1;
      }
      return `${n < 0 ? '-' : ''}${round(shown, shown >= 100 || step === 0 ? 0 : 1)} ${BYTE_STEPS[step]}`;
    }
    case 'percent':
      return `${round(n, size < 10 ? 1 : 0)}%`;
    case 'seconds':
      if (size >= 3600) return `${round(n / 3600, 1)} h`;
      if (size >= 120) return `${round(n / 60, 1)} min`;
      return `${round(n, 1)} s`;
    case 'milliseconds':
      return size >= 1000 ? `${round(n / 1000, 1)} s` : `${round(n, 0)} ms`;
    case 'count':
      return round(n, Number.isInteger(n) ? 0 : 1);
    default:
      return round(n, 2);
  }
}

/** A count of lines is a count, and text has no unit, whatever was stored. */
function unitOf(check: Described): string | null {
  if (check.assertion.expect === 'lines') return 'count';
  if (check.assertion.expect === 'text') return 'none';
  return check.unit ?? null;
}

const NUMBER_WORDS: Record<string, (value: string) => string> = {
  lt: (v) => `below ${v}`,
  lte: (v) => `at ${v} or below`,
  gt: (v) => `above ${v}`,
  gte: (v) => `at ${v} or above`,
  eq: (v) => `at ${v}`,
  ne: (v) => `at anything but ${v}`,
};

const TEXT_WORDS: Record<string, (value: string) => string> = {
  eq: (v) => `it reads ${v}`,
  ne: (v) => `it does not read ${v}`,
  contains: (v) => `it contains ${v}`,
  not_contains: (v) => `it does not contain ${v}`,
  empty: () => 'nothing is found',
  not_empty: () => 'something is found',
};

/** The healthy condition's own words, and whether it is about a number. */
function condition(check: Described): { numeric: boolean; words: string } {
  const { expect, op, value } = check.assertion;
  if (expect === 'text') {
    const words = TEXT_WORDS[op];
    return { numeric: false, words: words ? words(String(value ?? '')) : `the output ${op} ${value ?? ''}`.trim() };
  }
  const threshold = asNumber(value);
  const shown = threshold === null ? String(value ?? '') : formatNumber(threshold, unitOf(check));
  const words = NUMBER_WORDS[op];
  return { numeric: true, words: words ? words(shown) : `${op} ${shown}` };
}

/** After a value: "Healthy above 2 GB", "Healthy when it reads ACTIVE", "Healthy when nothing is found". */
export function healthyWhen(check: Described): string {
  const { numeric, words } = condition(check);
  return numeric ? `Healthy ${words}` : `Healthy when ${words}`;
}

/** Under the label "Healthy when": "the value is above 2 GB", "it reads ACTIVE". */
export function healthyCondition(check: Described): string {
  const { numeric, words } = condition(check);
  if (!numeric) return words;
  return `the ${check.assertion.expect === 'lines' ? 'count' : 'value'} is ${words}`;
}

function clip(text: string): string {
  const line = text.split('\n').map((l) => l.trim()).filter(Boolean).join(', ');
  return line.length > TEXT_SHOWN ? `${line.slice(0, TEXT_SHOWN)}...` : line;
}

/**
 * What the last run saw, or null when that is not known here: the monitor has
 * not run, or the reader is a viewer.
 */
export function lastValue(check: Described): string | null {
  if (check.last_observed === undefined || !check.last_run_at) return null;
  const stored = check.last_observed ?? '';
  const observed = stored.trim();
  const { expect } = check.assertion;
  if (expect === 'lines') {
    const lines = observed.split('\n').filter((l) => l.trim()).length;
    // Past what the server keeps, the count is only a lower bound. The cut is judged
    // on the stored text before trimming, so a cut that ends in a newline still counts.
    return `${formatNumber(lines, 'count')}${stored.length >= OBSERVED_MAX_CHARS ? ' or more' : ''} found`;
  }
  if (expect === 'text') return observed ? clip(observed) : 'Nothing found';
  if (!observed) return 'Nothing printed';
  const n = asNumber(observed);
  return n === null ? clip(observed) : formatNumber(n, unitOf(check));
}

/**
 * What one past run saw, in the words Last value uses. Null when that is not known
 * here: the run could not run, or the reader is a viewer.
 */
export function runValue(
  check: Described, run: { status: string; observed?: string | null; at: string }, sameRevision: boolean,
): string | null {
  if (run.status === 'error' || run.observed === undefined) return null;
  // An older version of the monitor may have counted or compared another way: its output is shown as printed.
  if (!sameRevision) return clip(run.observed ?? '') || 'Nothing printed';
  return lastValue({ ...check, last_observed: run.observed, last_run_at: run.at });
}

/** The line under a monitor's title: "18.1 GB. Healthy above 2 GB." */
export function valueLine(check: Described): string {
  const seen = lastValue(check);
  return `${seen ? `${seen}. ` : ''}${healthyWhen(check)}.`;
}

export function every(seconds: number): string {
  if (seconds % 86400 === 0) return `every ${seconds / 86400}d`;
  if (seconds % 3600 === 0) return `every ${seconds / 3600}h`;
  return `every ${Math.round(seconds / 60)}m`;
}

const RESULT_WORDS: Record<string, string> = { pass: 'OK', fail: 'firing', error: 'in error' };

/**
 * The Last checked cell. A stale monitor says what its last result was, because
 * the status no longer does: "was OK 1d ago".
 */
export function lastChecked(check: Described, ago: string): string {
  if (!check.last_run_at) return check.stale ? 'never ran' : 'not run yet';
  if (!check.stale) return ago;
  const result = RESULT_WORDS[check.last_status ?? ''];
  return result ? `was ${result} ${ago}` : ago;
}
