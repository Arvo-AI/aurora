// Where the workspace token is kept: the operating system's keychain, not a
// file.
//
// A coding agent reads files freely, and a harness will hand it a whole folder
// when asked ("allow ~/.aurora/*"). A token in config.json is then one `cat`
// away from a model that was only looking at Aurora's state. In the keychain
// it is not in any file, so it cannot be picked up by reading, listing,
// searching or backing up ~/.aurora.
//
// This is not a wall. Anything running as the same user can ask the keychain
// the way this file does. It removes the accident, not a deliberate act.
//
// macOS: the `security` tool, run on a real install. Linux: `secret-tool`
// (libsecret), written from its manual and not run by us. Anywhere else, or
// when the keychain refuses, the token stays in config.json with owner-only
// permissions, as before.

import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import os from 'node:os';
import path from 'node:path';

export const SERVICE = 'aurora-sre';
const TIMEOUT_MS = 8000;
// What Aurora issues. Anything else is not put on a command line or into a keychain.
const TOKEN_SHAPE = /^[A-Za-z0-9._~+/=-]{8,512}$/;

// 'keychain' or 'file'. A home that is not the default one is a test, a rig or
// a container, and none of those should write to a person's keychain.
export function tokenStore(env = process.env, platform = os.platform()) {
  const asked = String(env.AURORA_TOKEN_STORE || '').toLowerCase();
  if (asked === 'file' || asked === 'keychain') return asked;
  if (env.AURORA_HOME) return 'file';
  return platform === 'darwin' || platform === 'linux' ? 'keychain' : 'file';
}

// One keychain entry per Aurora home, so two homes never share a token.
export function account(home) {
  return `laptop-${createHash('sha256').update(path.resolve(home)).digest('hex').slice(0, 16)}`;
}

function defaultRun(file, args, input) {
  return new Promise((resolve) => {
    let child;
    try {
      child = spawn(file, args, { stdio: ['pipe', 'pipe', 'ignore'], windowsHide: true });
    } catch {
      resolve({ ok: false, stdout: '' });
      return;
    }
    let stdout = '';
    const timer = setTimeout(() => child.kill('SIGKILL'), TIMEOUT_MS);
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.on('error', () => { clearTimeout(timer); resolve({ ok: false, stdout: '' }); });
    child.on('close', (code) => { clearTimeout(timer); resolve({ ok: code === 0, stdout }); });
    child.stdin.on('error', () => {});
    child.stdin.end(input || '');
  });
}

export function createSecrets({ platform = os.platform(), run = defaultRun } = {}) {
  if (platform === 'darwin') {
    const tool = '/usr/bin/security';
    return {
      // The token goes in on stdin (`security -i` reads commands there), so it
      // is never an argument another process could see in the process list.
      async save(name, token) {
        if (!TOKEN_SHAPE.test(token)) return false;
        const command = `add-generic-password -U -s "${SERVICE}" -a "${name}" -l "Aurora laptop token" -w "${token}"\n`;
        return (await run(tool, ['-i'], command)).ok;
      },
      async load(name) {
        const found = await run(tool, ['find-generic-password', '-s', SERVICE, '-a', name, '-w']);
        const token = found.ok ? found.stdout.trim() : '';
        return TOKEN_SHAPE.test(token) ? token : null;
      },
      async remove(name) {
        return (await run(tool, ['delete-generic-password', '-s', SERVICE, '-a', name])).ok;
      },
    };
  }
  if (platform === 'linux') {
    const tool = 'secret-tool';
    return {
      async save(name, token) {
        if (!TOKEN_SHAPE.test(token)) return false;
        return (await run(tool, ['store', '--label=Aurora laptop token', 'service', SERVICE, 'account', name], token)).ok;
      },
      async load(name) {
        const found = await run(tool, ['lookup', 'service', SERVICE, 'account', name]);
        const token = found.ok ? found.stdout.trim() : '';
        return TOKEN_SHAPE.test(token) ? token : null;
      },
      async remove(name) {
        return (await run(tool, ['clear', 'service', SERVICE, 'account', name])).ok;
      },
    };
  }
  return { save: async () => false, load: async () => null, remove: async () => false };
}
