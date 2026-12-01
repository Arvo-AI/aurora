// Where the CLI keeps its state: one folder in the home directory.

import { chmod, mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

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
  };
};

export async function ensureHome(env = process.env) {
  const p = paths(env);
  await mkdir(p.root, { recursive: true, mode: 0o700 });
  await mkdir(p.work, { recursive: true, mode: 0o700 });
  return p;
}

export async function readConfig(env = process.env) {
  try {
    const config = JSON.parse(await readFile(paths(env).config, 'utf8'));
    return config && typeof config === 'object' ? config : null;
  } catch {
    return null;
  }
}

// The config holds the token, so it is written whole, then moved into place,
// and only its owner can read it.
export async function writeConfig(config, env = process.env) {
  const p = await ensureHome(env);
  const temporary = `${p.config}.${process.pid}.tmp`;
  await writeFile(temporary, `${JSON.stringify(config, null, 2)}\n`, { mode: 0o600 });
  await chmod(temporary, 0o600);
  await rename(temporary, p.config);
}

export async function removeHome(env = process.env) {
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
