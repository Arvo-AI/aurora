// What runs at the start of every coding-agent session. It has to be quick
// and it has to be quiet: it prints only when Aurora finished an investigation
// while no session was open, or when the workspace is about to stop working.

import { createApi } from './api.js';
import { apiUrl, patchConfig, readConfig, readState, writeState } from './config.js';
import { block, take } from './findings.js';

const DAY_MS = 24 * 60 * 60 * 1000;

async function claimReminder(config, env) {
  if (!config.claim_expires_at || config.claimed) return '';
  const left = Date.parse(config.claim_expires_at) - Date.now();
  if (Number.isNaN(left) || left > DAY_MS) return '';
  const state = await readState(env);
  if (state.claim_reminder_at && Date.now() - state.claim_reminder_at < DAY_MS) return '';
  await writeState({ claim_reminder_at: Date.now() }, env);
  return left > 0
    ? 'Aurora\'s workspace on this laptop has not been claimed and stops within a day. Tell the user once: they keep it by running "aurora claim" and opening the link it prints.'
    : '';
}

export async function sessionStart({ env = process.env, out = process.stdout, deps = {} } = {}) {
  const config = await readConfig(env);
  if (!config?.token) return 0;
  const api = deps.api || createApi({ url: apiUrl(config, env), token: config.token, timeoutMs: 4000 });
  const parts = [];
  // Once the workspace is claimed, the link and its deadline mean nothing.
  const onClaimed = async () => {
    if (config.claimed) return;
    config.claimed = true;
    await patchConfig({ claimed: true }, env);
  };
  try {
    const found = await take({ api, env, onClaimed });
    if (found.length) parts.push(block(found));
  } catch {
    // Offline or slow: say nothing and let the session start.
  }
  try {
    const reminder = await claimReminder(config, env);
    if (reminder) parts.push(reminder);
  } catch {
    // never block a session on a reminder
  }
  if (parts.length) out.write(`${parts.join('\n\n')}\n`);
  return 0;
}
