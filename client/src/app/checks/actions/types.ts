// A monitor is an Action that runs on a schedule and ends with a verdict.

export const PRIORITIES = ['critical', 'high', 'medium', 'low'] as const;
export type Priority = typeof PRIORITIES[number];

/** An Action as GET /api/actions sends it. The last three fields are there for monitors on a newer server. */
export interface ActionItem {
  id: string;
  name: string;
  instructions: string;
  trigger_type: string;
  trigger_config: { interval_seconds?: number; monitor?: boolean; notify_maker?: string; muted_until?: string } | null;
  enabled: boolean;
  created_at: string | null;
  is_system: boolean;
  run_count: number;
  last_run_at: string | null;
  last_run_status: 'pending' | 'running' | 'success' | 'error' | null;
  last_verdict?: 'ok' | 'problem' | 'unsure' | null;
  last_summary?: string | null;
  last_run_session_id?: string | null;
  /** The name of the person who set it up. */
  created_by_name?: string | null;
  /** Aurora set it up by itself, after discovery or when someone asked it to watch everything. */
  made_by_aurora?: boolean;
  /** Why it did, in one sentence. */
  made_why?: string | null;
  /** The id of the system's monitor, when this one watches one part of a system. */
  part_of?: string | null;
  /** How many monitors of its parts a system's monitor has. */
  parts?: number;
  /** Its checks run between its runs and can start one early. */
  has_checks?: boolean;
  checks?: MonitorCheck[];
  last_run_started_by?: StartedBy | null;
}

/**
 * One check of a monitor. off: it started a run and has not read healthy since. paused: it started
 * two runs that found nothing wrong. broken: it could not run twice in a row.
 */
export interface MonitorCheck {
  name: string;
  state: 'ok' | 'off' | 'paused' | 'broken';
}

/**
 * Why a run started early. recovered: the checks read healthy again while the monitor had a problem
 * open. lost: what none of its checks could reach. second_look: a check went off, the run found
 * nothing, and the check turned out to be right.
 */
export interface StartedBy {
  checks: string[];
  recovered: boolean;
  lost?: string[];
  second_look?: boolean;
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
  /** When its mute ends, while it has one. */
  muted_until: string | null;
  status: 'ok' | 'problem' | 'unknown' | 'error' | null;
  /** The latest result, in one sentence. */
  answer: string | null;
  last_run_at: string | null;
  running: boolean;
  session_id: string | null;
  /** Who set it up, or null when that person is gone. */
  maker: string | null;
  /** Aurora set it up by itself: nobody chose it, so there is no maker to message. */
  by_aurora: boolean;
  /** Why Aurora set it up, when it did. */
  why: string | null;
  /** It watches one part of a system Aurora studied: it has checks before its first run. */
  is_part: boolean;
  /** How many monitors of its parts are deleted with it. */
  parts: number;
  /** When the person who set it up gets a Slack message. */
  notify_maker: NotifyMaker;
  /** Whether its checks can start a run before the next one is due. */
  has_checks: boolean;
  checks: MonitorCheck[];
  /** The checks that started its latest run, or null when its schedule or a person did. */
  started_by: StartedBy | null;
}

/**
 * When the person who set up a monitor gets a Slack message: the server's notify_maker.
 * `you` is what the help says to them, when they create the monitor; `them` is what a
 * monitor's row says, where whoever reads it may be someone else.
 */
export const NOTIFY_MAKER_OPTIONS = [
  { value: 'off', label: 'Off', you: '', them: '' },
  {
    value: 'cause', label: 'Only when the cause is known',
    you: "You'll personally get a Slack message with the root cause each time this monitor finds a problem.",
    them: 'They personally get a Slack message with the root cause each time this monitor finds a problem.',
  },
  {
    value: 'found_and_cause', label: 'When it finds a problem and when the cause is known',
    you: "You'll personally get a Slack message as soon as this monitor finds a problem, and another with the root cause.",
    them: 'They personally get a Slack message as soon as this monitor finds a problem, and another with the root cause.',
  },
] as const;
export type NotifyMaker = typeof NOTIFY_MAKER_OPTIONS[number]['value'];

/** Anything the server has not saved as an option reads as off, as the server reads it. */
export function notifyMakerOf(value: unknown): NotifyMaker {
  return value === 'cause' || value === 'found_and_cause' ? value : 'off';
}

/** What the option gets the person who set up the monitor, then what it does not change. */
export function notifyMakerHelp(value: NotifyMaker, reader: 'you' | 'them'): string {
  const chosen = NOTIFY_MAKER_OPTIONS.find((o) => o.value === value)?.[reader];
  return [chosen, 'The people in charge are notified either way.'].filter(Boolean).join(' ');
}

export interface ChecksResponse {
  questions: Question[];
}
