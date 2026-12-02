// Starts one program with an argument list. No shell is ever involved, so
// nothing in an argument can become a second command.

import { spawn } from 'node:child_process';
import { access, stat } from 'node:fs/promises';
import { constants } from 'node:fs';
import path from 'node:path';

const MAX_BYTES = 512 * 1024;
const NAME = /^[a-z0-9][a-z0-9._-]*$/i;

// Windows starts a program by its extension. Only real executables are started
// here. A .cmd or .bat launcher runs inside cmd.exe, and with a shell in the
// way a word of an argument can become a second command, which is the one
// thing this file exists to rule out. (Node refuses to start one without a
// shell in any case.)
const WINDOWS_PROGRAMS = ['.exe', '.com'];
const WINDOWS_SCRIPTS = ['.cmd', '.bat', '.ps1'];

const folders = (env, platform) => String(env.PATH || env.Path || '')
  .split(platform === 'win32' ? ';' : path.delimiter).filter(Boolean);

async function firstFile(env, platform, names) {
  for (const dir of folders(env, platform)) {
    for (const name of names) {
      const candidate = path.join(dir, name);
      try {
        if ((await stat(candidate)).isFile()) return candidate;
      } catch {
        // not here
      }
    }
  }
  return null;
}

// On Windows: the script a program starts through when it has no executable of
// its own (az.cmd, and what npm installs). Null anywhere else.
// Never run: it is found so that the refusal can say why.
export async function launcherScript(program, env = process.env, platform = process.platform) {
  if (platform !== 'win32' || !NAME.test(program)) return null;
  return firstFile(env, platform, WINDOWS_SCRIPTS.map((ext) => program + ext));
}

export async function which(program, env = process.env, platform = process.platform) {
  if (!NAME.test(program)) return null;
  // No executable bit on Windows: being a file with a program's extension is the test.
  if (platform === 'win32') return firstFile(env, platform, WINDOWS_PROGRAMS.map((ext) => program + ext));
  for (const dir of folders(env, platform)) {
    const candidate = path.join(dir, program);
    try {
      if ((await stat(candidate)).isFile()) {
        await access(candidate, constants.X_OK);
        return candidate;
      }
    } catch {
      // not here
    }
  }
  return null;
}

export function run(file, args, { env, cwd, timeoutMs }) {
  return new Promise((resolve) => {
    const started = Date.now();
    const out = { stdout: [], stderr: [] };
    const sizes = { stdout: 0, stderr: 0 };
    let truncated = false;
    let timedOut = false;
    let settled = false;
    let child;
    const finish = (exitCode, spawnError) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({
        exit_code: spawnError ? null : exitCode,
        stdout: Buffer.concat(out.stdout).toString('utf8'),
        stderr: spawnError ? String(spawnError.message || spawnError) : Buffer.concat(out.stderr).toString('utf8'),
        timed_out: timedOut,
        truncated,
        duration_ms: Date.now() - started,
      });
    };
    try {
      child = spawn(file, args, { env, cwd, shell: false, stdio: ['ignore', 'pipe', 'pipe'], windowsHide: true });
    } catch (error) {
      finish(null, error);
      return;
    }
    const timer = setTimeout(() => {
      timedOut = true;
      child.kill('SIGKILL');
    }, timeoutMs);
    for (const stream of ['stdout', 'stderr']) {
      child[stream].on('data', (chunk) => {
        const room = MAX_BYTES - sizes[stream];
        if (room <= 0) {
          truncated = true;
          // Far past the limit, the output is no longer worth waiting for.
          if (sizes[stream] > MAX_BYTES * 8) child.kill('SIGKILL');
          sizes[stream] += chunk.length;
          return;
        }
        out[stream].push(chunk.subarray(0, room));
        if (chunk.length > room) truncated = true;
        sizes[stream] += chunk.length;
      });
    }
    child.on('error', (error) => finish(null, error));
    child.on('close', (code) => finish(code, null));
  });
}
