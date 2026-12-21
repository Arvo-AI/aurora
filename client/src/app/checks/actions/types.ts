// A monitor is an Action that runs on a schedule and ends with a verdict.

export const PRIORITIES = ['critical', 'high', 'medium', 'low'] as const;
export type Priority = typeof PRIORITIES[number];

/** An Action as GET /api/actions sends it. The last three fields are there for monitors on a newer server. */
export interface ActionItem {
  id: string;
  name: string;
  instructions: string;
  trigger_type: string;
  trigger_config: { interval_seconds?: number; monitor?: boolean; notify_maker?: boolean } | null;
  enabled: boolean;
  created_at: string | null;
  is_system: boolean;
  run_count: number;
  last_run_at: string | null;
  last_run_status: 'pending' | 'running' | 'success' | 'error' | null;
  last_verdict?: 'ok' | 'problem' | 'unsure' | null;
  last_summary?: string | null;
  last_run_session_id?: string | null;
  /** The name (or email) of the person who set it up. */
  created_by_name?: string | null;
}

/** A monitor as a row shows it. */
export interface Question {
  id: string;
  /** What it watches. */
  question: string;
  title: string;
  priority: Priority | null;
  interval_seconds: number;
  state: 'live' | 'retired';
  /** False when the Action is disabled: it is not run on its schedule. */
  enabled: boolean;
  status: 'ok' | 'problem' | 'unknown' | 'error' | null;
  /** The latest result, in one sentence. */
  answer: string | null;
  last_run_at: string | null;
  running: boolean;
  session_id: string | null;
  /** Who set it up, or null when that person is gone. */
  maker: string | null;
  /** Whether the person who set it up gets a Slack message when it finds a problem. */
  notify_maker: boolean;
}

export interface ChecksResponse {
  questions: Question[];
}
