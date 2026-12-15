// What runs for the length of one coding-agent session, whatever started it:
// this laptop answers Aurora's read-only commands, and finished investigations
// are fetched as they appear. `aurora watch` (a Claude Code monitor) and
// `aurora mcp` (an MCP server any harness can start) are two ways in.
//
// Several sessions can be open at once. One engine talks to Aurora (lead.js);
// the others stand by, show what the first one fetched, and take over when it
// stops.

import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { createApi } from './api.js';
import { apiUrl, patchConfig, paths, readState, writeState } from './config.js';
import { collect } from './inventory.js';
import { BEAT_MS, STALE_MS, STAND_BY_MS, lead } from './lead.js';
import { alive } from './parent.js';
import { loop, sleep } from './runner.js';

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

// The config as it is on disk now. Read from the file, never the keychain.
// null with no config, undefined when unreadable.
const onDisk = (env) => readFile(paths(env).config, 'utf8')
  .then((text) => JSON.parse(text), (error) => (error.code === 'ENOENT' ? null : undefined))
  .catch(() => undefined);

// When that config was made. A new one is made whenever the token changes, so
// this says which token an engine is answering for.
const configStamp = async (env) => {
  const config = await onDisk(env);
  return config ? config.created_at ?? null : config;
};

// Whether an engine on this laptop is being answered by Aurora right now, for
// the config the laptop has now.
export async function answered(env = process.env) {
  const state = await readState(env);
  return Date.now() - (state.last_poll_at || 0) < 60000 && alive(state.watch_pid)
    && (state.poll_config === undefined || state.poll_config === await configStamp(env));
}

// Runs until `signal` aborts or Aurora says this laptop is no longer welcome.
// `collectFindings` fetches what is new (findings.take or findings.hold) and
// `onFindings` is told about each batch. It is given `api: null` while another
// session's engine is the one talking to Aurora: then only what is already on
// this laptop can be shown. Resolves with why it stopped.
export async function runEngine({
  config, env = process.env, signal: session, collectFindings, onFindings, deps = {},
}) {
  const api = deps.api || createApi({ url: apiUrl(config, env), token: config.token });
  const runEnv = withSetupEnv(env, config);
  const pace = { beatMs: BEAT_MS, staleMs: STALE_MS, standByMs: STAND_BY_MS, configMs: 2000, ...(deps.lead || {}) };
  let leading = false;

  // An engine holds the config it started with. After setup with another token,
  // or an uninstall, that config is no longer this laptop's: stop, so the lock
  // goes to the engine setup started for the new one. Setup with the same
  // token may have changed what Aurora can read: that takes effect here, now.
  const stamp = config.created_at ?? null;
  const own = new AbortController();
  const { signal } = own;
  const end = () => own.abort();
  session?.addEventListener('abort', end, { once: true });
  if (session?.aborted) end();
  const sameConfig = setInterval(async () => {
    const now = await onDisk(env);
    if (now === undefined) return;
    if ((now?.created_at ?? null) !== stamp) end();
    else if (now?.scope) config.scope = now.scope;
  }, pace.configMs);

  const onClaimed = async () => {
    if (config.claimed) return;
    config.claimed = true;
    await patchConfig({ claimed: true }, env);
  };
  const check = async () => {
    try {
      const found = await collectFindings({ api: leading ? api : null, env, onClaimed });
      if (found.length) await onFindings(found);
    } catch {
      // Tried again on the next round; a finding stays pending until acknowledged.
    }
  };
  const timers = [setTimeout(check, FIRST_FINDINGS_MS), setInterval(check, FINDINGS_EVERY_MS)];

  try {
    while (!signal?.aborted) {
      const lease = await lead(env, pace);
      if (!lease) {
        await sleep(pace.standByMs, signal);
        continue;
      }
      // This session's own stop, or losing the lock, ends the polling.
      const mine = new AbortController();
      const stop = () => mine.abort();
      signal?.addEventListener('abort', stop, { once: true });
      if (signal?.aborted) stop();
      const beat = setInterval(() => {
        lease.renew().then((held) => { if (!held) stop(); }, () => {});
      }, pace.beatMs);
      leading = true;
      let ended;
      try {
        refreshInventory(api, config, runEnv).catch(() => {});
        ended = await loop({
          api,
          config,
          env: runEnv,
          signal: mine.signal,
          deps: deps.runner || {},
          onPoll: () => {
            writeState({ last_poll_at: Date.now(), watch_pid: process.pid, poll_config: stamp }, env).catch(() => {});
          },
        });
      } finally {
        leading = false;
        clearInterval(beat);
        signal?.removeEventListener('abort', stop);
        await lease.release().catch(() => {});
      }
      // Aurora said stop (token gone, workspace expired), or the session ended.
      if (ended.stopped !== 'aborted' || signal?.aborted) return ended;
      // Otherwise another engine took the lock: stand by again.
    }
    return { stopped: 'aborted' };
  } finally {
    clearTimeout(timers[0]);
    clearInterval(timers[1]);
    clearInterval(sameConfig);
  }
}
