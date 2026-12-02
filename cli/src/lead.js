// One engine per laptop.
//
// Every open coding-agent session starts an engine (`aurora watch` or
// `aurora mcp`). Only one of them talks to Aurora: it holds this lock, polls
// for commands and fetches findings. The others stand by and look again every
// few seconds, so one of them takes over when the holder's session ends.
//
// The lock is a file with the holder's process id. The holder touches it every
// few seconds. It is free when the file is gone, when its process is gone, or
// when it has not been touched for a while (a process that hangs, or a process
// id the system has since given to something else).

import { randomBytes } from 'node:crypto';
import { open, readFile, rm, stat, utimes } from 'node:fs/promises';
import { paths } from './config.js';

export const BEAT_MS = 10 * 1000;
export const STALE_MS = 45 * 1000;
export const STAND_BY_MS = 5 * 1000;

const alive = (pid) => {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
};

async function read(file) {
  let touched;
  try {
    touched = (await stat(file)).mtimeMs;
  } catch {
    return null;
  }
  try {
    const data = JSON.parse(await readFile(file, 'utf8'));
    return { pid: data?.pid, id: data?.id, touched };
  } catch {
    // Being written right now, or damaged: its age decides.
    return { pid: null, id: null, touched };
  }
}

function lease(file, id) {
  return {
    // Still the holder: say so. False when another engine has taken over or
    // the lock is gone (an uninstall removes the whole folder).
    async renew() {
      const current = await read(file);
      if (!current || current.id !== id) return false;
      const now = new Date();
      await utimes(file, now, now).catch(() => {});
      return true;
    },
    async release() {
      const current = await read(file);
      if (current && current.id === id) await rm(file, { force: true });
    },
  };
}

// Become the engine for this laptop, or null when another one is.
export async function lead(env = process.env, { staleMs = STALE_MS, isAlive = alive } = {}) {
  const file = paths(env).engine;
  const id = randomBytes(8).toString('hex');
  const body = JSON.stringify({ pid: process.pid, id, since: new Date().toISOString() });
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      const handle = await open(file, 'wx', 0o600);
      try {
        await handle.writeFile(body);
      } finally {
        await handle.close();
      }
      return lease(file, id);
    } catch (error) {
      // No folder to put it in (uninstalled) or not writable: nothing to lead.
      if (error.code !== 'EEXIST') return null;
    }
    const current = await read(file);
    if (current) {
      const quiet = Date.now() - current.touched >= staleMs;
      const gone = current.pid !== null && !isAlive(current.pid);
      if (!quiet && !gone) return null;
      await rm(file, { force: true });
    }
  }
  return null;
}
