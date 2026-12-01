// The process that lives exactly as long as one coding-agent session.
//
// The agent starts it when a session opens and stops it when the session
// ends. While it runs, this laptop answers Aurora's read-only commands, and a
// finished investigation is printed here as one line, which the agent hands
// to its model. With no session open, nothing runs.

import { execFile } from 'node:child_process';
import { createApi } from './api.js';
import { apiUrl, readConfig, readState, writeConfig, writeState } from './config.js';
import { line, take } from './findings.js';
import { collect } from './inventory.js';
import { loop } from './runner.js';

const FINDINGS_EVERY_MS = 30 * 1000;
const FIRST_FINDINGS_MS = 4 * 1000;
const PARENT_EVERY_MS = 10 * 1000;
const INVENTORY_MAX_AGE_MS = 6 * 60 * 60 * 1000;

const alive = (pid) => {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
};

// The nearest ancestor that is the coding agent, so this process can stop when
// it does even if nothing tells it to. Best effort: null when it cannot tell.
export function agentPid(start = process.ppid) {
  return new Promise((resolve) => {
    execFile('ps', ['-A', '-o', 'pid=,ppid=,comm='], { timeout: 3000, maxBuffer: 4 * 1024 * 1024 }, (error, stdout) => {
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

async function refreshInventory(api, config, env) {
  const state = await readState(env);
  if (state.inventory_at && Date.now() - state.inventory_at < INVENTORY_MAX_AGE_MS) return;
  const { inventory } = await collect(config.scope, { env });
  await api.putInventory(inventory);
  await writeState({ inventory_at: Date.now() }, env);
}

export async function watch({ env = process.env, out = process.stdout, deps = {} } = {}) {
  const config = await readConfig(env);
  // Not set up: stay silent. A plugin left behind must never nag.
  if (!config?.token) return 0;
  const api = deps.api || createApi({ url: apiUrl(config, env), token: config.token });
  const controller = new AbortController();
  const stop = () => controller.abort();
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
  process.once('SIGHUP', stop);
  // The agent closed its end: nobody is reading, so there is nothing to stay for.
  out.on?.('error', stop);

  const parent = await (deps.agentPid || agentPid)();
  const timers = [];
  timers.push(setInterval(() => {
    if (process.ppid === 1 || (parent && !alive(parent))) stop();
  }, PARENT_EVERY_MS));

  const onClaimed = async () => {
    if (config.claimed) return;
    config.claimed = true;
    await writeConfig(config, env);
  };
  const announce = async () => {
    try {
      for (const finding of await take({ api, env, onClaimed })) out.write(`${line(finding)}\n`);
    } catch {
      // Tried again on the next round; a finding stays pending until acknowledged.
    }
  };
  timers.push(setTimeout(announce, FIRST_FINDINGS_MS));
  timers.push(setInterval(announce, FINDINGS_EVERY_MS));

  refreshInventory(api, config, env).catch(() => {});
  const ended = await loop({
    api,
    config,
    env,
    signal: controller.signal,
    deps: deps.runner || {},
    onPoll: () => { writeState({ last_poll_at: Date.now(), watch_pid: process.pid }, env).catch(() => {}); },
  });
  for (const timer of timers) { clearTimeout(timer); clearInterval(timer); }

  if (ended.stopped === 'CLAIM_EXPIRED') {
    const state = await readState(env);
    // Said once a day at most. Without it the product would simply go quiet.
    if (!state.expired_notice_at || Date.now() - state.expired_notice_at > 24 * 60 * 60 * 1000) {
      out.write(`Aurora stopped watching: this workspace was never claimed and its trial time ran out. `
        + `Tell the user they can keep it by opening ${config.claim_url || 'the claim link from setup'} .\n`);
      await writeState({ expired_notice_at: Date.now() }, env);
    }
  }
  return 0;
}
