/** As much of a chat message as this needs. */
export interface SaidSoFar {
  sender: string;
  /**
   * Set by the server on the result of such a run (auto_monitors._answer), and on nothing else:
   * the run's name, which the message that started it carries too.
   */
  late_reply?: boolean | string;
  toolCalls?: Array<{ tool_name: string; output?: unknown; timestamp?: string }>;
}

type ToolCall = NonNullable<SaidSoFar['toolCalls']>[number];

const startedARun = (m: SaidSoFar): ToolCall | undefined => (m.toolCalls ?? []).find((tc) =>
  tc.tool_name === 'manage_alert' && /status\W+started/.test(typeof tc.output === 'string' ? tc.output : JSON.stringify(tc.output ?? '')));

/**
 * A run from long ago whose result never came (its worker died) is not waited for on every later
 * visit. The time is the server's, written without its zone: a day on top covers any zone.
 */
function longOver(call: ToolCall, now: number): boolean {
  const at = Date.parse(call.timestamp ?? '');
  return !Number.isNaN(at) && now - at > GIVE_UP_MS + 24 * 60 * 60_000;
}

/** The run's name in what the tool answered ("run": 32 hex digits), or '' in a chat from before runs had one. */
function runOf(call: ToolCall): string {
  const said = typeof call.output === 'string' ? call.output : JSON.stringify(call.output ?? '');
  return /"run"\W+([0-9a-f]{32})\b/.exec(said)?.[1] ?? '';
}

/**
 * The latest run started in a chat, and whether its result is there: [index of the message that
 * started it, came]. -1 when no run was started, or the latest was long ago.
 *
 * A result belongs to a run by the run's name, wherever it sits: the result of an earlier run
 * can be saved below the message that starts the next one. Without a name, by sitting below.
 */
function latestRun(messages: SaidSoFar[], now: number): [number, boolean] {
  for (let i = messages.length - 1; i >= 0; i--) {
    const call = startedARun(messages[i]);
    if (!call) continue;
    if (longOver(call, now)) return [-1, false];
    const run = runOf(call);
    const came = run
      ? messages.some((m) => m.late_reply === run)
      : messages.slice(i + 1).some((m) => Boolean(m.late_reply));
    return [i, came];
  }
  return [-1, false];
}

/**
 * The index of the message in which Aurora started a run that adds its result to the chat when
 * it ends (setting up monitors by itself), while that result is not there yet. -1 otherwise.
 * What was said since changes nothing: the result comes when the run is over.
 */
export function awaitsLateReply(messages: SaidSoFar[], now = Date.now()): number {
  const [at, came] = latestRun(messages, now);
  return came ? -1 : at;
}

/**
 * Whether the stored chat holds the result of the run the *page* awaits. Not so while the turn
 * that started the run is not saved yet: messages the turn itself adds are not the result, and
 * neither is the result of an earlier run, which is all the stored chat has until then.
 */
export function lateReplyCame(stored: SaidSoFar[], page: SaidSoFar[] = stored): boolean {
  const now = Date.now();
  const at = latestRun(page, now)[0];
  const call = at >= 0 ? startedARun(page[at]) : undefined;
  const run = call ? runOf(call) : '';
  return run ? stored.some((m) => m.late_reply === run) : latestRun(stored, now)[1];
}

/**
 * Whether the stored chat has the turn that started the run the *page* awaits. That turn is saved
 * only when its stream ends: until then, showing the stored chat would take the turn off the page,
 * and the wait with it. True when the page awaits no run that has a name.
 */
export function holdsAwaitedRun(stored: SaidSoFar[], page: SaidSoFar[]): boolean {
  const at = awaitsLateReply(page);
  const call = at >= 0 ? startedARun(page[at]) : undefined;
  const run = call ? runOf(call) : '';
  return !run || stored.some((m) => {
    const started = startedARun(m);
    return started !== undefined && runOf(started) === run;
  });
}

/** How many results of such runs a chat holds: the stored chat has one the page does not show yet when it has more. */
export function lateReplies(messages: SaidSoFar[]): number {
  return messages.filter((m) => Boolean(m.late_reply)).length;
}

const QUICK_MS = 10_000;
const SLOW_MS = 30_000;
const QUICK_FOR_MS = 5 * 60_000;
// A run may take the investigation limit after its wait in the queue: an hour by default, and
// three at most (MAX_INVESTIGATION_TIMEOUT_SECONDS in server/chat/investigation_timeout.py).
const GIVE_UP_MS = 195 * 60_000;

/** How long to wait before looking again, *waited* ms after the wait began. Null: stop looking. */
export function nextLookMs(waited: number): number | null {
  if (waited >= GIVE_UP_MS) return null;
  return waited < QUICK_FOR_MS ? QUICK_MS : SLOW_MS;
}
