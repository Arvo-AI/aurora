// `aurora watch`: the process a Claude Code monitor keeps alive for exactly one
// session.
//
// While it runs, this laptop answers Aurora's read-only commands, and a
// finished investigation is printed here as one line, which Claude Code hands
// to its model. With no session open, nothing runs.

import { readConfig, readState, writeState } from './config.js';
import { runEngine } from './engine.js';
import { hold, line, take } from './findings.js';
import { desktop, notification } from './notify.js';
import { AGENT, alive, ancestors, parentGone } from './parent.js';

const PARENT_EVERY_MS = 10 * 1000;
// How long the engine setup started waits before it picks what to follow.
const SETTLE_MS = 20 * 1000;

// The nearest ancestor that is the coding agent, so this process can stop when
// it does even if nothing tells it to. Best effort: null when it cannot tell.
export async function agentPid(start = process.ppid, platform = process.platform) {
  // On Windows this process stops when the one that started it does (parent.js).
  if (platform === 'win32') return null;
  return (await ancestors({ start, platform })).find((entry) => AGENT.test(entry.name))?.pid ?? null;
}

export async function watch({ env = process.env, out = process.stdout, deps = {}, follow } = {}) {
  const config = await readConfig(env);
  // Not set up: stay silent. A plugin left behind must never nag.
  if (!config?.token) return 0;
  const controller = new AbortController();
  const stop = () => controller.abort();
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
  process.once('SIGHUP', stop);
  // The agent closed its end: nobody is reading, so there is nothing to stay for.
  out.on?.('error', stop);

  // `--follow PID,PID`: started by setup (setup.js), which has returned by the
  // time this looks. They are what was above setup, nearest first, and the
  // session is the nearest one still there: the coding agent, or the terminal
  // when a person typed setup. 0 when none is left.
  let session = follow ? null : await (deps.agentPid || agentPid)();
  const settle = follow && setTimeout(() => {
    session = String(follow).split(',').map(Number).find((pid) => pid > 1 && alive(pid)) ?? 0;
  }, deps.settleMs ?? SETTLE_MS);
  const watchdog = setInterval(() => {
    if ((!follow && parentGone()) || session === 0 || (session && !alive(session))) stop();
  }, deps.everyMs ?? PARENT_EVERY_MS);

  const ended = await runEngine({
    config,
    env,
    signal: controller.signal,
    // A monitor line reaches the model at once, so findings are shown, not held.
    // Nobody reads what the engine setup started prints: it holds them for
    // whoever can show them, and the laptop tells the person itself.
    collectFindings: follow ? (args) => (args.api ? hold(args) : []) : take,
    onFindings: async (found) => {
      for (const finding of found) {
        if (!follow) out.write(`${line(finding)}\n`);
        else if (config.notify !== false) await desktop(notification(finding), { env });
      }
    },
    deps,
  });
  clearInterval(watchdog);
  clearTimeout(settle);

  if (ended.stopped === 'CLAIM_EXPIRED' && !follow) {
    const state = await readState(env);
    // Said once a day at most. Without it the product would simply go quiet.
    if (!state.expired_notice_at || Date.now() - state.expired_notice_at > 24 * 60 * 60 * 1000) {
      out.write(`Aurora stopped watching: this workspace was never claimed and its trial time ran out. `
        + 'Tell the user they can keep it by running "aurora claim" and opening the link it prints.\n');
      await writeState({ expired_notice_at: Date.now() }, env);
    }
  }
  return 0;
}
