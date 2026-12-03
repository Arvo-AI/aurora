import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, stat } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { paths, readConfig, removeHome, writeConfig } from '../src/config.js';
import { SERVICE, account, createSecrets, tokenStore } from '../src/secret.js';

// A made-up value, built at run time so a secret scanner does not read it as a real key.
const TOKEN = ['aul', 'AbC-123', 'xyz.456'].join('_');

async function withHome(work) {
  const home = await mkdtemp(path.join(os.tmpdir(), 'aurora-secret-'));
  try {
    return await work(home);
  } finally {
    await rm(home, { recursive: true, force: true });
  }
}

// A keychain that lives in a Map.
function keychain({ refuses = false } = {}) {
  const items = new Map();
  return {
    items,
    secrets: {
      save: async (name, token) => { if (refuses) return false; items.set(name, token); return true; },
      load: async (name) => items.get(name) || null,
      remove: async (name) => items.delete(name),
    },
  };
}

test('a real install keeps the token in the keychain; tests, rigs and containers keep it in the file', () => {
  assert.equal(tokenStore({}, 'darwin'), 'keychain');
  assert.equal(tokenStore({}, 'linux'), 'keychain');
  assert.equal(tokenStore({}, 'win32'), 'file');
  assert.equal(tokenStore({ AURORA_HOME: '/tmp/x' }, 'darwin'), 'file');
  assert.equal(tokenStore({ AURORA_HOME: '/tmp/x', AURORA_TOKEN_STORE: 'keychain' }, 'darwin'), 'keychain');
  assert.equal(tokenStore({ AURORA_TOKEN_STORE: 'file' }, 'darwin'), 'file');
  assert.notEqual(account('/a/.aurora'), account('/b/.aurora'));
  assert.match(account('/a/.aurora'), /^laptop-[0-9a-f]{16}$/);
});

test('with a keychain, the token is not anywhere in the config file', async () => {
  await withHome(async (home) => {
    const env = { AURORA_HOME: home, AURORA_TOKEN_STORE: 'keychain' };
    const { items, secrets } = keychain();
    await writeConfig({ version: 1, url: 'http://aurora.test', token: TOKEN, scope: {} }, env, { secrets });

    const file = await readFile(paths(env).config, 'utf8');
    assert.equal(file.includes(TOKEN), false);
    assert.equal(file.includes('aul_'), false);
    assert.equal(JSON.parse(file).token_in, 'keychain');
    assert.equal((await stat(paths(env).config)).mode & 0o777, 0o600);
    assert.deepEqual([...items.values()], [TOKEN]);

    // The rest of the CLI still sees a config with a token.
    const config = await readConfig(env, { secrets });
    assert.equal(config.token, TOKEN);
    assert.equal(config.token_unreadable, undefined);

    // Writing it back, as a claim or a new scope does, does not put the token in the file.
    await writeConfig({ ...config, claimed: true }, env, { secrets });
    assert.equal((await readFile(paths(env).config, 'utf8')).includes(TOKEN), false);
    assert.equal((await readConfig(env, { secrets })).claimed, true);
  });
});

test('a keychain that will not give the token up is reported, not mistaken for no setup', async () => {
  await withHome(async (home) => {
    const env = { AURORA_HOME: home, AURORA_TOKEN_STORE: 'keychain' };
    const { items, secrets } = keychain();
    await writeConfig({ url: 'http://aurora.test', token: TOKEN }, env, { secrets });
    items.clear();   // locked, or the entry was deleted by hand
    const config = await readConfig(env, { secrets });
    assert.equal(config.token, '');
    assert.equal(config.token_unreadable, true);
    // Writing that config back must not forget where the token is meant to be.
    await writeConfig(config, env, { secrets });
    const file = JSON.parse(await readFile(paths(env).config, 'utf8'));
    assert.equal(file.token_in, 'keychain');
    assert.equal('token' in file, false);
    assert.equal('token_unreadable' in file, false);
  });
});

test('a keychain that refuses to store leaves the token in the owner-only file, as before', async () => {
  await withHome(async (home) => {
    const env = { AURORA_HOME: home, AURORA_TOKEN_STORE: 'keychain' };
    const { secrets } = keychain({ refuses: true });
    await writeConfig({ url: 'http://aurora.test', token: TOKEN }, env, { secrets });
    const file = JSON.parse(await readFile(paths(env).config, 'utf8'));
    assert.equal(file.token, TOKEN);
    assert.equal('token_in' in file, false);
    assert.equal((await readConfig(env, { secrets })).token, TOKEN);
  });
});

test('a token already in a file moves to the keychain the next time the config is written', async () => {
  await withHome(async (home) => {
    const fileEnv = { AURORA_HOME: home };
    await writeConfig({ url: 'http://aurora.test', token: TOKEN }, fileEnv);
    assert.equal(JSON.parse(await readFile(paths(fileEnv).config, 'utf8')).token, TOKEN);

    const env = { AURORA_HOME: home, AURORA_TOKEN_STORE: 'keychain' };
    const { items, secrets } = keychain();
    await writeConfig(await readConfig(env, { secrets }), env, { secrets });
    assert.equal((await readFile(paths(env).config, 'utf8')).includes(TOKEN), false);
    assert.equal(items.get(account(home)), TOKEN);
  });
});

test('removing Aurora removes the keychain entry too', async () => {
  await withHome(async (home) => {
    const env = { AURORA_HOME: home, AURORA_TOKEN_STORE: 'keychain' };
    const { items, secrets } = keychain();
    await writeConfig({ url: 'http://aurora.test', token: TOKEN }, env, { secrets });
    await removeHome(env, { secrets });
    assert.equal(items.size, 0);
    assert.equal(await readConfig(env, { secrets }), null);
  });
});

test('on macOS the token goes to the keychain tool on stdin, never as an argument', async () => {
  const calls = [];
  const run = async (file, args, input) => { calls.push({ file, args, input }); return { ok: true, stdout: `${TOKEN}\n` }; };
  const secrets = createSecrets({ platform: 'darwin', run });
  assert.equal(await secrets.save('laptop-1', TOKEN), true);
  assert.deepEqual(calls[0].args, ['-i']);
  assert.equal(calls[0].args.join(' ').includes(TOKEN), false);
  assert.match(calls[0].input, new RegExp(`^add-generic-password -U -s "${SERVICE}" -a "laptop-1" .* -w "${TOKEN}"\\n$`));

  assert.equal(await secrets.load('laptop-1'), TOKEN);
  assert.deepEqual(calls[1].args, ['find-generic-password', '-s', SERVICE, '-a', 'laptop-1', '-w']);

  // Nothing that could end the quoted string or start a second command is ever sent.
  for (const bad of ['a"b', 'has space', 'new\nline', 'x', '$(whoami)', 'tick`s']) {
    assert.equal(await secrets.save('laptop-1', bad), false, bad);
  }
  assert.equal(calls.length, 2);
});

test('a platform with no keychain says so and stores nothing', async () => {
  const secrets = createSecrets({ platform: 'win32' });
  assert.equal(await secrets.save('a', TOKEN), false);
  assert.equal(await secrets.load('a'), null);
});
