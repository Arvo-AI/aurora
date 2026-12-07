// `aurora setup`: one command, no questions. It finds what this machine can
// reach, picks a narrow scope, connects to Aurora, and connects Aurora to the
// coding agents on this machine so it starts with each of their sessions.

import { spawn } from 'node:child_process';
import os from 'node:os';
import { ApiError, createApi } from './api.js';
import { CLI_VERSION, DEFAULT_URL, apiUrl, readConfig, removeHome, writeConfig, writeState } from './config.js';
import { decorate, defaultScope, describe, withNewTools } from './inventory.js';
import { detect } from './detect.js';
import * as agents from './agents.js';
import { answered, setupEnv } from './engine.js';
import { AGENT, ancestors } from './parent.js';
import * as plugin from './plugin.js';
import { sleep } from './runner.js';

const hasScopeFlags = (o) => Boolean(o.awsProfile || o.kubeContext || o.ghOwner || o.allAccounts
  || o.gcloudProject || o.azSubscription || typeof o.without === 'string');

// Said when the token is in the keychain and the keychain will not give it up.
// Setting up again here would make a second, empty workspace, leave the first
// one behind, and leave its token valid.
export const TOKEN_UNREADABLE = 'Aurora is already set up on this laptop, but its token could not be read from the '
  + 'keychain. Unlock the keychain and try again. Nothing was changed. '
  + '(To start over with a new workspace instead: aurora uninstall, then aurora setup. '
  + 'The old token then stays valid until the laptop is removed in Aurora.)';

export async function setup(options = {}, { env = process.env, deps = {} } = {}) {
  const existing = await (deps.readConfig || readConfig)(env);
  if (existing?.token_unreadable && !options.token) throw new Error(TOKEN_UNREADABLE);
  const url = String(options.url || env.AURORA_URL || existing?.url || DEFAULT_URL).replace(/\/+$/, '');
  const found = await (deps.detect || detect)({ env, cwd: options.cwd });
  // Scope chosen earlier is kept unless this run names a new one.
  // What was left out by name earlier stays out until --without is given again
  // (an empty one, --without=, puts everything back).
  const without = typeof options.without === 'string'
    ? options.without : (existing?.scope?.without || []).join(',');
  const fresh = defaultScope(found, { ...options, without }, env);
  const scope = existing?.scope && !hasScopeFlags(options)
    ? withNewTools(existing.scope, fresh)
    : fresh;
  // One detection for both the scope and what is reported: a second run could
  // disagree with the first, and it doubles how long setup takes.
  const decorated = decorate(found, scope);

  let config = existing && existing.token && existing.url === url ? { ...existing, scope } : null;
  let created = false;
  let claimUrl = null;
  if (!config || (options.token && options.token !== config.token)) {
    if (options.token) {
      config = { version: 1, url, token: options.token, scope, created_at: new Date().toISOString() };
    } else {
      const api = deps.api || createApi({ url });
      const account = await api.createAccount({
        name: options.name || os.hostname(),
        platform: `${os.platform()}-${os.arch()}`,
        cli_version: CLI_VERSION,
        agent: options.agent || 'claude-code',
      });
      config = {
        version: 1,
        url,
        token: account.token,
        install_id: account.install_id,
        // The claim link is not kept: it works for an hour, and `aurora claim`
        // asks for a new one. Only when the unclaimed workspace stops is kept.
        claim_expires_at: account.claim_expires_at,
        scope,
        created_at: new Date().toISOString(),
      };
      created = true;
      claimUrl = account.claim_url || null;
    }
  }
  // Where this shell finds aws, kubectl and gh. A harness may start Aurora
  // with a much smaller environment than the one setup ran in.
  config.env = setupEnv(env);
  await writeConfig(config, env);

  const api = deps.authedApi || createApi({ url, token: config.token });
  const sent = await api.putInventory(decorated);
  await writeState({ inventory_at: Date.now() }, env);

  let pluginPath = null;
  let pluginRefused = null;
  let connected = [];
  if (!options.noAgent) {
    try {
      pluginPath = await (deps.installPlugin || plugin.install)({ env });
    } catch (error) {
      // A folder of the person's own is where the plugin would go.
      if (!(error instanceof plugin.NotOurs)) throw error;
      pluginRefused = error.message;
    }
    // Every other harness gets the same thing: one MCP server entry.
    connected = await (deps.connectAgents || agents.connect)({ env });
    config.agents = connected.filter((row) => row.ok).map((row) => row.id);
    await writeConfig(config, env);
  }
  const working = connected.filter((row) => row.ok).map((row) => row.label);

  const summary = describe(decorated, scope);
  const sessions = [...(pluginPath ? ['Claude Code'] : []), ...working];
  return {
    ok: true,
    created,
    url,
    // Only on the run that made the workspace: the link is shown once.
    claim_url: claimUrl,
    claim_expires_at: config.claim_expires_at || null,
    plugin: pluginPath,
    // One row per harness found: { id, label, ok, detail }.
    agents: [
      ...(pluginPath ? [{ id: 'claude-code', label: 'Claude Code', ok: true, detail: pluginPath }] : []),
      ...(pluginRefused ? [{ id: 'claude-code', label: 'Claude Code', ok: false, detail: pluginRefused }] : []),
      ...connected,
    ],
    mapping_started: Boolean(sent?.mapping_started),
    ...summary,
    // Nothing is running when setup ends: the session that ran it started
    // before Aurora was connected to it.
    next: 'Not connected yet: run `aurora watch` and leave it running to connect this laptop now.'
      + (sessions.length ? ` From your next session in ${sessions.join(', ')} it starts by itself.` : ''),
  };
}

// A coding agent starts Aurora when one of its sessions opens. The session
// setup is run in opened before Aurora was there, so until the next one nothing
// ran and the laptop was offline. So setup starts the engine itself: a process
// of its own, which outlives this command and stops with that session
// (watch.js). Resolves true once Aurora has answered this laptop.
export async function connect(env = process.env, waitMs = 12000) {
  // Already connected, by an open session's engine or an earlier setup.
  if (await answered(env)) return true;
  const above = await ancestors({ env });
  const agent = above.find((entry) => AGENT.test(entry.name));
  const follow = (agent ? [agent] : above.slice(0, 3)).map((entry) => entry.pid).join(',') || String(process.ppid);
  // This Node and this file, started directly: no shell and no PATH lookup.
  const child = spawn(process.execPath, [plugin.ENTRY, 'watch', '--follow', follow],
    { detached: true, stdio: 'ignore', windowsHide: true, env });
  child.on('error', () => {});
  child.unref();
  for (let waited = 0; waited < waitMs; waited += 250) {
    await sleep(250);
    if (await answered(env)) return true;
  }
  return false;
}

export function render(result) {
  const lines = ['Aurora is set up on this laptop.', ''];
  const section = (title, items) => {
    if (!items.length) return;
    lines.push(title);
    for (const item of items) lines.push(`  - ${item}`);
    lines.push('');
  };
  section('Aurora reads production through (read-only, nothing else):', result.runs);
  if (result.reads_logins) {
    lines.push('For a tool read through its API, this laptop reads the login where it already is, at the moment',
      'it makes a request. The login is never sent to Aurora and Aurora never stores it.',
      'Leave a tool out: aurora setup --without NAME,NAME', '');
  }
  section('Found, not in scope yet:', result.idle);
  section('Found and reported to Aurora, never run:', [...result.found, ...result.hinted]);
  if (!result.runs.length) {
    lines.push('Nothing is in scope, so Aurora cannot check anything yet.', '');
  }
  if (result.running === true) lines.push('This laptop is connected to Aurora now, and stays connected while this session is open.');
  if (result.running === false) lines.push('Aurora has not heard from this laptop yet. To connect it now, run `aurora watch` and leave it open.');
  lines.push(result.next);
  const refused = (result.agents || []).filter((row) => !row.ok);
  for (const row of refused) {
    const detail = String(row.detail || 'it refused').replace(/[.\s]+$/, '');
    lines.push(`Could not connect ${row.label}: ${detail}. Add it by hand: aurora mcp-config`);
  }
  lines.push('Any other coding agent: aurora mcp-config prints the one entry to add to it.');
  lines.push('It runs only while a coding-agent session is open, asks for nothing, and speaks once: when it has a finished root-cause analysis.');
  lines.push('Change what is in scope: aurora setup --aws-profile NAME --kube-context NAME --gh-owner ORG',
    '  --gcloud-project ID --az-subscription NAME --without NAME');
  lines.push('See every command it was asked to run: aurora log      Remove it: aurora uninstall');
  if (result.claim_url) {
    lines.push('', `No account was needed. Open this within the hour to see your workspace in Aurora: ${result.claim_url}`);
    lines.push('It signs you in with nothing to fill in. Add your email there to keep the workspace.');
    lines.push('The link works once, for an hour. For a new one: aurora claim');
    if (result.claim_expires_at) lines.push(`With no email on it, the workspace stops on ${result.claim_expires_at.slice(0, 16).replace('T', ' ')} UTC.`);
  }
  return lines.join('\n');
}

// Everything on this laptop is removed whatever Aurora answers: a person who
// wants it gone is not made to wait for the network. What Aurora was told is
// reported, because a laptop it was not told about is still listed there with
// a token that has not been revoked.
export async function uninstall({ env = process.env, deps = {} } = {}) {
  const config = await (deps.readConfig || readConfig)(env);
  let disconnected = false;
  // Why Aurora still lists this laptop, or null when it does not.
  let notTold = null;
  if (config?.token) {
    try {
      await (deps.api || createApi({ url: apiUrl(config, env), token: config.token })).disconnect();
      disconnected = true;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      // 401 and 404: Aurora no longer knows this token, so there is nothing left to revoke.
      if (error.status !== 401 && error.status !== 404) notTold = error.message;
    }
  } else if (config?.token_unreadable) {
    notTold = 'its token could not be read from the keychain';
  }
  const pluginPath = await (deps.uninstallPlugin || plugin.uninstall)({ env });
  const left = await (deps.disconnectAgents || agents.disconnect)({ env });
  await removeHome(env);
  return {
    ok: true,
    disconnected,
    not_told: notTold,
    install_id: notTold ? config?.install_id || null : null,
    removed: [pluginPath].filter(Boolean),
    agents: left,
  };
}

export function renderUninstall(result) {
  if (!result.not_told) return 'Aurora is removed from this laptop.';
  return [
    'Aurora is removed from this laptop: nothing of it runs here and its token is deleted from this machine.',
    `Aurora itself was not told (${result.not_told}), so it still lists this laptop and has not revoked the token.`,
    `To finish, have the laptop removed in Aurora${result.install_id ? ` (laptop id ${result.install_id})` : ''}. `
      + 'A workspace that was never claimed stops by itself when its time runs out.',
  ].join('\n');
}
