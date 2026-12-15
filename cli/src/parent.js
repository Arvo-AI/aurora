// Whether the process that started this one is still there.
//
// On macOS and Linux an orphan is handed to process 1, so its parent id
// changes, and that is the test. On Windows the parent id never changes, so
// the parent itself is asked for: signal 0 sends nothing and only says whether
// the process exists. The Windows half is written from Node's documentation
// and has not been run by us on a Windows machine.

import { execFile } from 'node:child_process';
import path from 'node:path';

export const alive = (pid) => {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
};

const STARTED_BY = process.ppid;

export function parentGone({
  platform = process.platform, ppid = process.ppid, startedBy = STARTED_BY, isAlive = alive,
} = {}) {
  if (platform !== 'win32') return ppid === 1;
  return !isAlive(startedBy);
}

// A coding agent, by the name of its process.
export const AGENT = /(^|[/\\])(claude|cursor|codex)[^/\\]*$/i;

const read = (file, args, timeout) => new Promise((resolve) => {
  execFile(file, args, { timeout, maxBuffer: 4 * 1024 * 1024, windowsHide: true },
    (error, stdout) => resolve(error ? '' : String(stdout)));
});

// The processes above `start`, nearest first, as { pid, name }: the name is the
// program's path where the system gives it. Empty when the process table
// cannot be read. Windows has no /bin/ps: PowerShell reads it there.
export async function ancestors({ start = process.ppid, platform = process.platform, env = process.env } = {}) {
  const windows = platform === 'win32';
  // Full paths: a program found through PATH could be someone else's.
  const out = windows
    ? await read(path.win32.join(env.SystemRoot || 'C:\\Windows', 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe'),
      ['-NoProfile', '-NonInteractive', '-Command', 'Get-CimInstance Win32_Process | ForEach-Object { '
        + "'{0} {1} {2}' -f $_.ProcessId, $_.ParentProcessId, $(if ($_.ExecutablePath) { $_.ExecutablePath } else { $_.Name }) }"], 15000)
    : await read('/bin/ps', ['-A', '-o', 'pid=,ppid=,comm='], 3000);
  const table = new Map();
  for (const row of out.split(/\r?\n/)) {
    const match = row.trim().match(/^(\d+)\s+(\d+)\s+(.*)$/);
    if (match) table.set(Number(match[1]), { ppid: Number(match[2]), name: match[3] });
  }
  let pid = start;
  // Git Bash starts a program through a process that is gone a moment later,
  // so Windows does not know which shell really started this one. Git Bash's
  // own ps, which sits next to that sh.exe, does: PID, PPID, PGID, WINPID.
  const sh = windows && start === process.ppid && table.get(start)?.name;
  if (sh && /\\usr\\bin\\[^\\]+$/i.test(sh)) {
    const rows = (await read(path.win32.join(path.win32.dirname(sh), 'ps.exe'), [], 5000))
      .split(/\r?\n/).map((row) => row.trim().split(/\s+/).map(Number));
    const parent = rows.find((row) => row[3] === process.pid)?.[1];
    pid = rows.find((row) => row[0] === parent)?.[3] ?? start;
  }
  const chain = [];
  for (; chain.length < 12 && pid > 1 && table.has(pid); pid = table.get(pid).ppid) {
    chain.push({ pid, name: table.get(pid).name });
  }
  return chain;
}
