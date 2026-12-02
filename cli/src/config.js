// Where the CLI keeps its state: one folder in the home directory.

import { chmod, mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { account, createSecrets, tokenStore } from './secret.js';

export const DEFAULT_URL = 'https://aurora-ai.net';
export const CLI_VERSION = '0.1.0';

export function home(env = process.env) {
  return env.AURORA_HOME || path.join(os.homedir(), '.aurora');
}

export const paths = (env = process.env) => {
  const root = home(env);
  return {
    root,
    config: path.join(root, 'config.json'),
    audit: path.join(root, 'audit.log'),
    work: path.join(root, 'work'),
    state: path.join(root, 'state.json'),
    lock: path.join(root, 'findings.lock'),
    engine: path.join(root, 'engine.lock'),
  };
};

export async function ensureHome(env = process.env) {
  const p = paths(env);
  await mkdir(p.root, { recursive: true, mode: 0o700 });
  await mkdir(p.work, { recursive: true, mode: 0o700 });
  return p;
}

// The config as the rest of the CLI uses it, token included. On a real install
// the token is not in the file: `token_in: "keychain"` says where it is
// (secret.js). When the keychain will not give it up, `token` is empty and
// `token_unreadable` says why the laptop looks unconfigured.
export async function readConfig(env = process.env, deps = {}) {
  let config;
  try {
    config = JSON.parse(await readFile(paths(env).config, 'utf8'));
  } catch {
    return null;
  }
  if (!config || typeof config !== 'object') return null;
  if (config.token_in === 'keychain' && !config.token) {
    const token = await (deps.secrets || createSecrets()).load(account(home(env)));
    config.token = token || '';
    if (!token) config.token_unreadable = true;
  }
  return config;
}

// Written whole, then moved into place, and only its owner can read it. The
// token goes to the keychain when there is one, and stays out of the file.
export async function writeConfig(config, env = process.env, deps = {}) {
  const p = await ensureHome(env);
  const onDisk = { ...config };
  delete onDisk.token_unreadable;
  if (!onDisk.token) delete onDisk.token;
  if (config.token) {
    const kept = tokenStore(env) === 'keychain'
      && await (deps.secrets || createSecrets()).save(account(home(env)), config.token);
    if (kept) {
      delete onDisk.token;
      onDisk.token_in = 'keychain';
    } else {
      delete onDisk.token_in;
    }
  }
  const temporary = `${p.config}.${process.pid}.tmp`;
  await writeFile(temporary, `${JSON.stringify(onDisk, null, 2)}\n`, { mode: 0o600 });
  await chmod(temporary, 0o600);
  await rename(temporary, p.config);
}

// Change some fields of the config that is on disk now. A session holds the
// config it read when it started, and setup may have changed the scope since:
// writing that copy back would undo the change.
export async function patchConfig(patch, env = process.env, deps = {}) {
  const current = await readConfig(env, deps);
  if (!current) return null; // uninstalled in the meantime: do not bring it back
  const next = { ...current, ...patch };
  await writeConfig(next, env, deps);
  return next;
}

export async function removeHome(env = process.env, deps = {}) {
  // The keychain entry goes too, or an uninstall would leave a live token behind.
  if (tokenStore(env) === 'keychain') {
    await (deps.secrets || createSecrets()).remove(account(home(env))).catch(() => {});
  }
  await rm(paths(env).root, { recursive: true, force: true });
}

export async function readState(env = process.env) {
  try {
    return JSON.parse(await readFile(paths(env).state, 'utf8')) || {};
  } catch {
    return {};
  }
}

export async function writeState(patch, env = process.env) {
  const p = await ensureHome(env);
  const next = { ...(await readState(env)), ...patch };
  await writeFile(p.state, `${JSON.stringify(next)}\n`, { mode: 0o600 });
  return next;
}

export function apiUrl(config, env = process.env) {
  return String(env.AURORA_URL || config?.url || DEFAULT_URL).replace(/\/+$/, '');
}
