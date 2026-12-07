import test from 'node:test';
import assert from 'node:assert/strict';
import { access, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { ApiError } from '../src/api.js';
import { patchConfig, paths, readConfig, writeConfig } from '../src/config.js';
import * as plugin from '../src/plugin.js';
import { render, renderUninstall, setup, uninstall } from '../src/setup.js';

// Placeholders in the shape Aurora issues, obviously not real.
const PLACEHOLDER = ['placeholder', 'laptop', 'token'].join('-');
const BY_HAND = ['placeholder', 'given', 'by', 'hand'].join('-');
const INVENTORY = { schema: 1, tools: [], env_hints: [], config_hints: [], mcp_servers: [], repo: null };
const exists = (file) => access(file).then(() => true, () => false);

// A throwaway Aurora home and Claude Code folder. The token store is the
// file, so no test touches a real keychain.
async function withHome(work) {
  const root = await mkdtemp(path.join(os.tmpdir(), 'aurora-test-'));
  const env = {
    AURORA_HOME: path.join(root, 'aurora'),
    CLAUDE_CONFIG_DIR: path.join(root, 'claude'),
    AURORA_TOKEN_STORE: 'file',
    PATH: '',
  };
  try {
    return await work(env, root);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
}

function fakes(overrides = {}) {
  const calls = [];
  const deps = {
    detect: async () => INVENTORY,
    api: { createAccount: async () => { calls.push('createAccount'); return { token: PLACEHOLDER, install_id: 'i-new' }; } },
    authedApi: { putInventory: async () => { calls.push('putInventory'); return {}; } },
    installPlugin: async () => { calls.push('installPlugin'); return '/plugin'; },
    connectAgents: async () => [],
    ...overrides,
  };
  return { calls, deps };
}

const LOCKED = {
  version: 1, url: 'http://aurora.test', token: '', token_in: 'keychain', token_unreadable: true,
  install_id: 'i-first', scope: {},
};

test('setup does not make a second workspace when the token is there but cannot be read', async () => {
  await withHome(async (env) => {
    await mkdir(env.AURORA_HOME, { recursive: true });
    const onDisk = JSON.stringify({ version: 1, url: 'http://aurora.test', token_in: 'keychain', install_id: 'i-first', scope: {} });
    await writeFile(paths(env).config, onDisk);
    const { calls, deps } = fakes({ readConfig: async () => ({ ...LOCKED }) });
    await assert.rejects(setup({ url: 'http://aurora.test' }, { env, deps }), /Unlock the keychain and try again\. Nothing was changed/);
    assert.deepEqual(calls, [], 'no account, no inventory, no plugin');
    assert.equal(await readFile(paths(env).config, 'utf8'), onDisk);
  });
});

test('setup with a token given by hand still works when the old one cannot be read', async () => {
  await withHome(async (env) => {
    const { calls, deps } = fakes({ readConfig: async () => ({ ...LOCKED }) });
    const result = await setup({ url: 'http://aurora.test', token: BY_HAND, noAgent: true }, { env, deps });
    assert.equal(result.ok, true);
    assert.deepEqual(calls, ['putInventory']);
    assert.equal((await readConfig(env)).token, BY_HAND);
  });
});

test('uninstall says when Aurora was not told, and removes everything here either way', async () => {
  const cases = [
    { name: 'told', disconnect: async () => ({}), notTold: null, disconnected: true },
    {
      name: 'unreachable',
      disconnect: async () => { throw new ApiError('could not reach Aurora at http://aurora.test: ECONNREFUSED', 0); },
      notTold: /could not reach Aurora/,
      disconnected: false,
    },
    { name: 'server error', disconnect: async () => { throw new ApiError('Aurora answered 502', 502); }, notTold: /502/, disconnected: false },
    // Aurora no longer knows the token: there is nothing left to revoke.
    { name: 'token already gone', disconnect: async () => { throw new ApiError('invalid token', 401); }, notTold: null, disconnected: false },
  ];
  for (const { name, disconnect, notTold, disconnected } of cases) {
    await withHome(async (env) => {
      await writeConfig({ version: 1, url: 'http://aurora.test', token: PLACEHOLDER, install_id: 'i-1', scope: {} }, env);
      const result = await uninstall({
        env,
        deps: { api: { disconnect }, uninstallPlugin: async () => null, disconnectAgents: async () => [] },
      });
      assert.equal(result.disconnected, disconnected, name);
      if (notTold) {
        assert.match(result.not_told, notTold, name);
        assert.equal(result.install_id, 'i-1', name);
        assert.match(renderUninstall(result), /was not told/, name);
        assert.match(renderUninstall(result), /has not revoked the token/, name);
        assert.match(renderUninstall(result), /laptop id i-1/, name);
      } else {
        assert.equal(result.not_told, null, name);
        assert.equal(renderUninstall(result), 'Aurora is removed from this laptop.', name);
      }
      assert.equal(await exists(env.AURORA_HOME), false, name);
      assert.deepEqual(result.removed, [], name);
    });
  }
});

test('uninstall with a token that cannot be read says the token was not revoked', async () => {
  await withHome(async (env) => {
    const result = await uninstall({
      env,
      deps: {
        readConfig: async () => ({ ...LOCKED }),
        api: { disconnect: async () => { throw new Error('must not be called with no token'); } },
        uninstallPlugin: async () => null,
        disconnectAgents: async () => [],
      },
    });
    assert.match(result.not_told, /could not be read from the keychain/);
    assert.match(renderUninstall(result), /laptop id i-first/);
  });
});

test('a skills folder called aurora that Aurora did not make is never replaced or deleted', async () => {
  await withHome(async (env) => {
    const target = plugin.pluginDir(env);
    await mkdir(target, { recursive: true });
    await writeFile(path.join(target, 'SKILL.md'), 'my own notes about the aurora cluster\n');
    assert.equal(await plugin.owner(target), 'theirs');
    await assert.rejects(plugin.install({ env }), plugin.NotOurs);
    assert.equal(await plugin.uninstall({ env }), null);
    assert.equal(await readFile(path.join(target, 'SKILL.md'), 'utf8'), 'my own notes about the aurora cluster\n');

    // Setup goes on without Claude Code and says why.
    const { deps } = fakes({ installPlugin: undefined });
    delete deps.installPlugin;
    const result = await setup({ url: 'http://aurora.test' }, { env, deps });
    const row = result.agents.find((a) => a.id === 'claude-code');
    assert.equal(row.ok, false);
    assert.match(render(result), /Could not connect Claude Code: .* was left alone/);
    assert.equal(await readFile(path.join(target, 'SKILL.md'), 'utf8'), 'my own notes about the aurora cluster\n');
  });
});

test('the plugin folder Aurora made is replaced on setup and removed on uninstall', async () => {
  await withHome(async (env) => {
    const target = plugin.pluginDir(env);
    assert.equal(await plugin.owner(target), 'absent');
    assert.equal(await plugin.install({ env }), target);
    assert.equal(await plugin.owner(target), 'ours');
    assert.equal(await plugin.install({ env }), target, 'a second setup replaces it');
    assert.equal(await plugin.uninstall({ env }), target);
    assert.equal(await exists(target), false);
  });
});

test('marking a workspace claimed does not undo a scope change made since the session started', async () => {
  await withHome(async (env) => {
    const first = { version: 1, url: 'http://aurora.test', token: PLACEHOLDER, scope: { aws: { profiles: ['old'] } } };
    await writeConfig(first, env);
    // A session reads the config, then setup narrows the scope.
    await readConfig(env);
    await writeConfig({ ...first, scope: { aws: { profiles: ['new'] } } }, env);
    await patchConfig({ claimed: true }, env);
    const now = await readConfig(env);
    assert.deepEqual(now.scope, { aws: { profiles: ['new'] } });
    assert.equal(now.claimed, true);
    assert.equal(now.token, PLACEHOLDER);
  });
});

test('marking a workspace claimed after an uninstall does not bring the config back', async () => {
  await withHome(async (env) => {
    assert.equal(await patchConfig({ claimed: true }, env), null);
    assert.equal(await exists(paths(env).config), false);
  });
});

test('a tool that is found with nothing in scope says what was found and how to put it in scope', async () => {
  const { describe } = await import('../src/inventory.js');
  const tools = [
    { id: 'aws', runnable: false, accounts: [{ name: 'default' }, { name: 'prod' }] },
    { id: 'kubectl', runnable: false, accounts: [] },
  ];
  const { idle } = describe({ tools }, { aws: { profiles: [] }, kubectl: { contexts: [] } });
  assert.deepEqual(idle, [
    'aws: found, but no profile is in scope (found: default, prod; pass --aws-profile NAME)',
    'kubectl: found, but it has no context to use (set one up, then run aurora setup again)',
  ]);
});

test('setup says whether the laptop is connected now, and what to run when it is not', () => {
  const result = { runs: [], idle: [], found: [], hinted: [], next: 'NEXT' };
  assert.match(render({ ...result, running: true }), /This laptop is connected to Aurora now/);
  assert.match(render({ ...result, running: false }), /has not heard from this laptop yet\. To connect it now, run `aurora watch`/);
  assert.doesNotMatch(render(result), /connected to Aurora now|has not heard/);
});
