// `aurora setup`: one command, no questions. It finds what this machine can
// reach, picks a narrow scope, connects to Aurora and installs the plugin that
// starts Aurora with each coding-agent session.

import os from 'node:os';
import { ApiError, createApi } from './api.js';
import { CLI_VERSION, DEFAULT_URL, apiUrl, readConfig, removeHome, writeConfig, writeState } from './config.js';
import { collect, defaultScope, describe } from './inventory.js';
import { detect } from './detect.js';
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
  const { inventory } = await collect(scope, { env, cwd: options.cwd, ...(deps.detect ? { run: undefined } : {}) })
    .catch(() => ({ inventory: null }));
  const decorated = inventory || (await import('./inventory.js')).decorate(found, scope);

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
  await writeConfig(config, env);

  const api = deps.authedApi || createApi({ url, token: config.token });
  const sent = await api.putInventory(decorated);
  await writeState({ inventory_at: Date.now() }, env);

  let pluginPath = null;
  if (!options.noAgent) pluginPath = await (deps.installPlugin || plugin.install)({ env });

  const summary = describe(decorated, scope);
  return {
    ok: true,
    created,
    url,
    claim_url: config.claim_url || null,
    claim_expires_at: config.claim_expires_at || null,
    plugin: pluginPath,
    mapping_started: Boolean(sent?.mapping_started),
    ...summary,
    next: pluginPath
      ? 'Aurora starts with your next Claude Code session, or now if you run /reload-plugins.'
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
  lines.push('It runs only while a Claude Code session is open, asks for nothing, and speaks once: when it has a finished root-cause analysis.');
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
  await removeHome(env);
  return { ok: true, disconnected, removed: [pluginPath] };
}
