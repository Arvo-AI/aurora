// What runs for the length of one coding-agent session, whatever started it:
// this laptop answers Aurora's read-only commands, and finished investigations
// are fetched as they appear. `aurora watch` (a Claude Code monitor) and
// `aurora mcp` (an MCP server any harness can start) are two ways in.

import path from 'node:path';
import { createApi } from './api.js';
import { apiUrl, readState, writeConfig, writeState } from './config.js';
import { collect } from './inventory.js';
import { loop } from './runner.js';

const FINDINGS_EVERY_MS = 30 * 1000;
const FIRST_FINDINGS_MS = 4 * 1000;
const INVENTORY_MAX_AGE_MS = 6 * 60 * 60 * 1000;

// The few variables that decide where aws, kubectl and gh are and where they
// look for a login. Setup records them from the engineer's own shell.
export const SETUP_ENV = ['PATH', 'KUBECONFIG', 'AWS_CONFIG_FILE', 'AWS_SHARED_CREDENTIALS_FILE', 'GH_CONFIG_DIR'];

export function setupEnv(env = process.env) {
  const kept = {};
  for (const key of SETUP_ENV) {
    if (typeof env[key] === 'string' && env[key]) kept[key] = env[key];
  }
  return kept;
}

// A harness starts its helpers with whatever environment it likes: an editor
// opened from the Dock has a three-entry PATH, and some pass on only a short
// list of variables. What setup recorded fills in what is missing. A variable
// the process does have always wins.
export function withSetupEnv(env, config) {
  const saved = config?.env && typeof config.env === 'object' ? config.env : {};
  const next = { ...env };
  for (const key of SETUP_ENV) {
    const value = saved[key];
    if (typeof value !== 'string' || !value) continue;
    if (key === 'PATH') {
      const have = String(env.PATH || '').split(path.delimiter).filter(Boolean);
      const extra = value.split(path.delimiter).filter((dir) => dir && !have.includes(dir));
      next.PATH = [...have, ...extra].join(path.delimiter);
    } else if (!next[key]) {
      next[key] = value;
    }
  }
  return next;
}

async function refreshInventory(api, config, env) {
  const state = await readState(env);
  if (state.inventory_at && Date.now() - state.inventory_at < INVENTORY_MAX_AGE_MS) return;
  const { inventory } = await collect(config.scope, { env });
  await api.putInventory(inventory);
  await writeState({ inventory_at: Date.now() }, env);
}

// Runs until `signal` aborts or Aurora says this laptop is no longer welcome.
// `collectFindings` fetches what is new (findings.take or findings.hold) and
// `onFindings` is told about each batch. Resolves with why it stopped.
export async function runEngine({
  config, env = process.env, signal, collectFindings, onFindings, deps = {},
}) {
  const api = deps.api || createApi({ url: apiUrl(config, env), token: config.token });
  const runEnv = withSetupEnv(env, config);

  const onClaimed = async () => {
    if (config.claimed) return;
    config.claimed = true;
    await writeConfig(config, env);
  };
  const check = async () => {
    try {
      const found = await collectFindings({ api, env, onClaimed });
      if (found.length) await onFindings(found);
    } catch {
      // Tried again on the next round; a finding stays pending until acknowledged.
    }
  };
  const timers = [setTimeout(check, FIRST_FINDINGS_MS), setInterval(check, FINDINGS_EVERY_MS)];

  refreshInventory(api, config, runEnv).catch(() => {});
  const ended = await loop({
    api,
    config,
    env: runEnv,
    signal,
    deps: deps.runner || {},
    onPoll: () => { writeState({ last_poll_at: Date.now(), watch_pid: process.pid }, env).catch(() => {}); },
  });
  clearTimeout(timers[0]);
  clearInterval(timers[1]);
  return ended;
}
