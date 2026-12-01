// A local record of everything Aurora asked this laptop to run, and what was
// done about it. It never leaves the machine. `aurora log` prints it.

import { appendFile, rename, stat } from 'node:fs/promises';
import { ensureHome } from './config.js';

const MAX_BYTES = 5 * 1024 * 1024;

export async function record(entry, env = process.env) {
  try {
    const p = await ensureHome(env);
    try {
      if ((await stat(p.audit)).size > MAX_BYTES) await rename(p.audit, `${p.audit}.1`);
    } catch {
      // no log yet
    }
    await appendFile(p.audit, `${JSON.stringify({ at: new Date().toISOString(), ...entry })}\n`, { mode: 0o600 });
  } catch {
    // A full disk must not stop a read from running or being refused.
  }
}
