// `aurora watch`: the process a Claude Code monitor keeps alive for exactly one
// session.
//
// While it runs, this laptop answers Aurora's read-only commands, and a
// finished investigation is printed here as one line, which Claude Code hands
// to its model. With no session open, nothing runs.

import { execFile } from 'node:child_process';
import { readConfig, readState, writeState } from './config.js';
import { runEngine } from './engine.js';
import { line, take } from './findings.js';
import { alive, parentGone } from './parent.js';

const PARENT_EVERY_MS = 10 * 1000;

// The nearest ancestor that is the coding agent, so this process can stop when
// it does even if nothing tells it to. Best effort: null when it cannot tell.
export function agentPid(start = process.ppid, platform = process.platform) {
  // Windows has no /bin/ps. There this process stops when the one that started it does (parent.js).
  if (platform === 'win32') return Promise.resolve(null);
  return new Promise((resolve) => {
    // The full path: a program found through PATH could be someone else's `ps`.
    execFile('/bin/ps', ['-A', '-o', 'pid=,ppid=,comm='], { timeout: 3000, maxBuffer: 4 * 1024 * 1024 }, (error, stdout) => {
      if (error) { resolve(null); return; }
      const table = new Map();
      for (const row of stdout.split('\n')) {
        const match = row.trim().match(/^(\d+)\s+(\d+)\s+(.*)$/);
        if (match) table.set(Number(match[1]), { ppid: Number(match[2]), comm: match[3] });
      }
      let pid = start;
      for (let depth = 0; depth < 12 && pid > 1; depth += 1) {
        const entry = table.get(pid);
        if (!entry) break;
        if (/(^|\/)(claude|cursor|codex)[^/]*$/i.test(entry.comm)) { resolve(pid); return; }
        pid = entry.ppid;
      }
      resolve(null);
    });
  });
}

export async function watch({ env = process.env, out = process.stdout, deps = {} } = {}) {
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

  const parent = await (deps.agentPid || agentPid)();
  const watchdog = setInterval(() => {
    if (parentGone() || (parent && !alive(parent))) stop();
  }, PARENT_EVERY_MS);

  const ended = await runEngine({
    config,
    env,
    signal: controller.signal,
    // A monitor line reaches the model at once, so findings are shown, not held.
    collectFindings: take,
    onFindings: (found) => { for (const finding of found) out.write(`${line(finding)}\n`); },
    deps,
  });
  clearInterval(watchdog);

  if (ended.stopped === 'CLAIM_EXPIRED') {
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
