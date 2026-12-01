// `aurora setup`: one command, no questions. It finds what this machine can
// reach, picks a narrow scope, connects to Aurora, and connects Aurora to the
// coding agents on this machine so it starts with each of their sessions.

import os from 'node:os';
import { ApiError, createApi } from './api.js';
import { CLI_VERSION, DEFAULT_URL, apiUrl, readConfig, removeHome, writeConfig, writeState } from './config.js';
import { decorate, defaultScope, describe } from './inventory.js';
import { detect } from './detect.js';
import * as agents from './agents.js';
import { setupEnv } from './engine.js';
import * as plugin from './plugin.js';

const hasScopeFlags = (o) => Boolean(o.awsProfile || o.kubeContext || o.ghOwner || o.allAccounts);

export async function setup(options = {}, { env = process.env, deps = {} } = {}) {
  const existing = await readConfig(env);
  const url = String(options.url || env.AURORA_URL || existing?.url || DEFAULT_URL).replace(/\/+$/, '');
  const found = await (deps.detect || detect)({ env, cwd: options.cwd });
  // Scope chosen earlier is kept unless this run names a new one.
  const scope = existing?.scope && !hasScopeFlags(options)
    ? existing.scope
    : defaultScope(found, options, env);
  // One detection for both the scope and what is reported: a second run could
  // disagree with the first, and it doubles how long setup takes.
  const decorated = decorate(found, scope);

  let config = existing && existing.token && existing.url === url ? { ...existing, scope } : null;
  let created = false;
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
        claim_url: account.claim_url,
        claim_expires_at: account.claim_expires_at,
        scope,
        created_at: new Date().toISOString(),
      };
      created = true;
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
  let connected = [];
  if (!options.noAgent) {
    pluginPath = await (deps.installPlugin || plugin.install)({ env });
    // Every other harness gets the same thing: one MCP server entry.
    connected = await (deps.connectAgents || agents.connect)({ env });
    config.agents = connected.filter((row) => row.ok).map((row) => row.id);
    await writeConfig(config, env);
  }
  const working = connected.filter((row) => row.ok).map((row) => row.label);

  const summary = describe(decorated, scope);
  return {
    ok: true,
    created,
    url,
    claim_url: config.claim_url || null,
    claim_expires_at: config.claim_expires_at || null,
    plugin: pluginPath,
    // One row per harness found: { id, label, ok, detail }.
    agents: [
      ...(pluginPath ? [{ id: 'claude-code', label: 'Claude Code', ok: true, detail: pluginPath }] : []),
      ...connected,
    ],
    mapping_started: Boolean(sent?.mapping_started),
    ...summary,
    next: pluginPath
      ? `Aurora starts with your next session in ${['Claude Code', ...working].join(', ')}`
        + '. In Claude Code, /reload-plugins starts it now.'
      : 'Run `aurora watch` to connect this laptop now.',
  };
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
  section('Found, not in scope yet:', result.idle);
  section('Found and reported to Aurora, never run:', [...result.found, ...result.hinted]);
  if (!result.runs.length) {
    lines.push('Nothing is in scope, so Aurora cannot check anything yet.', '');
  }
  lines.push(result.next);
  const refused = (result.agents || []).filter((row) => !row.ok);
  for (const row of refused) lines.push(`Could not connect ${row.label}: ${row.detail || 'it refused'}. Add it by hand: aurora mcp-config`);
  lines.push('Any other coding agent: aurora mcp-config prints the one entry to add to it.');
  lines.push('It runs only while a coding-agent session is open, asks for nothing, and speaks once: when it has a finished root-cause analysis.');
  lines.push('Change what is in scope: aurora setup --aws-profile NAME --kube-context NAME --gh-owner ORG');
  lines.push('See every command it was asked to run: aurora log      Remove it: aurora uninstall');
  if (result.claim_url) {
    lines.push('', `No account was needed. To keep this workspace, open: ${result.claim_url}`);
    if (result.claim_expires_at) lines.push(`Unclaimed, it stops on ${result.claim_expires_at.slice(0, 16).replace('T', ' ')} UTC.`);
  }
  return lines.join('\n');
}

export async function uninstall({ env = process.env, deps = {} } = {}) {
  const config = await readConfig(env);
  let disconnected = false;
  if (config?.token) {
    try {
      await (deps.api || createApi({ url: apiUrl(config, env), token: config.token })).disconnect();
      disconnected = true;
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
    }
  }
  const pluginPath = await (deps.uninstallPlugin || plugin.uninstall)({ env });
  const left = await (deps.disconnectAgents || agents.disconnect)({ env });
  await removeHome(env);
  return { ok: true, disconnected, removed: [pluginPath], agents: left };
}
