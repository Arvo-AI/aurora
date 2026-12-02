import type { Assertion } from './plain';

// The code and the API call a monitor a "check". The page says "monitor".

export const PRIORITIES = ['critical', 'high', 'medium', 'low'] as const;
export type Priority = typeof PRIORITIES[number];

export type CheckState = 'silent' | 'proven' | 'retired';

export interface Check {
  id: string;
  name: string;
  /** What it watches, in plain words. Null until Aurora has written it. */
  title: string | null;
  unit: string | null;
  priority: Priority | null;
  priority_by_person: boolean;
  state: CheckState;
  revision: number;
  origin: { kind?: string; ref?: string };
  prediction: string;
  asset: string;
  pattern: string;
  provider: string;
  target: string;
  command: string;
  assertion: Assertion;
  interval_seconds: number;
  run_count: number;
  fail_count: number;
  error_count: number;
  consecutive_errors: number;
  hit_count: number;
  false_fire_count: number;
  last_status: 'pass' | 'fail' | 'error' | null;
  last_observed?: string | null;
  last_run_at: string | null;
  /** Its last result is too old to stand for now. Decided by the server. */
  stale: boolean;
  retired_reason: string | null;
  /** Aurora's reason for wanting a monitor a person asked for gone. Theirs to act on. */
  removal_suggested: string | null;
  /** Set when the version now running was written by Aurora with nobody present: when, and its reason. */
  changed_by_aurora?: { at: string; reason: string } | null;
  person_vouched?: boolean;
  paused_reason?: string | null;
}

/** A monitor someone asked for with Create monitor that is not in the list (yet). */
export interface MonitorRequest {
  id: string;
  text: string;
  status: 'writing' | 'failed';
  reason?: string;
  created_at: string;
}

/** A standing question Aurora re-investigates on a schedule and answers OK or Problem. */
export interface Question {
  id: string;
  question: string;
  title: string;
  priority: Priority | null;
  interval_seconds: number;
  state: 'live' | 'retired';
  status: 'ok' | 'problem' | 'unknown' | null;
  answer: string | null;
  /** Null for viewers. */
  evidence: string | null;
  last_run_at: string | null;
  running: boolean;
  stale: boolean;
  problem_since: string | null;
  incident_id: string | null;
  session_id: string | null;
  run_count: number;
  created_at: string;
}

/** One run of a monitor. What it printed and why it failed are absent for a viewer. */
export interface CheckRun {
  status: 'pass' | 'fail' | 'error';
  observed?: string;
  /** Why a run failed or could not run. Empty for a healthy one. */
  detail?: string;
  duration_ms: number | null;
  revision: number;
  at: string;
}

/** One stretch of failing runs: from the first run that failed to the first that passed again. */
export interface CheckFire {
  fired_at: string;
  cleared_at: string | null;
  /** How Aurora graded it afterwards: a real problem, a false alarm, or not graded. */
  outcome: 'hit' | 'false' | null;
  observed?: string;
  incident_id: string | null;
  /** True when this opened the incident, false when it joined one already open. */
  opened_incident: boolean;
}

export interface CheckHistory {
  runs: CheckRun[];
  fires: CheckFire[];
}

/** One past answer to a question. */
export interface QuestionRun {
  status: 'ok' | 'problem' | 'unknown';
  answer: string;
  /** Null for viewers. */
  evidence: string | null;
  incident_id: string | null;
  at: string;
}

export interface QuestionHistory {
  runs: QuestionRun[];
}

export interface ChecksResponse {
  enabled: boolean;
  checks: Check[];
  /** Absent on an older server. */
  questions: Question[];
  can_edit: boolean;
  /** Some monitors have no title yet and Aurora is writing them. */
  describing: boolean;
  requests: MonitorRequest[];
}
