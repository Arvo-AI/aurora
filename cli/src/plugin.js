// Puts Aurora into Claude Code as a plugin in the personal skills folder.
//
// A folder under ~/.claude/skills that has a .claude-plugin/plugin.json loads
// in every session with nothing else to configure, and deleting the folder
// removes it completely. Nothing is added to a shell startup file and no
// service is registered with the operating system.

import { cp, mkdir, readFile, rm, stat, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
export const TEMPLATE = path.join(here, '..', 'plugin');
export const ENTRY = path.join(here, '..', 'bin', 'aurora.js');

export function pluginDir(env = process.env) {
  const base = env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), '.claude');
  return path.join(base, 'skills', 'aurora');
}

const quote = (value) => `"${String(value).replace(/(["\\$`])/g, '\\$1')}"`;

// The monitor's command line is read by whichever shell Claude Code has: sh on
// macOS and Linux; on Windows Git Bash, or PowerShell when there is no Git
// Bash. PowerShell runs a line only when its first word is not a quoted
// string, and a backslash means something different in each shell. So on
// Windows the paths use forward slashes and the first word is bare: this Node
// when its path needs no quotes, `node` from PATH when it does.
export function monitorCommand(node, entry, rest, platform = process.platform) {
  if (platform !== 'win32') return `${quote(node)} ${quote(entry)} ${rest}`;
  const slashed = (value) => String(value).replace(/\\/g, '/');
  const program = /^[\w.:/~-]+$/.test(slashed(node)) ? slashed(node) : 'node';
  // Double quotes, which cmd reads as well. A path with a `$` or a backtick
  // gets single ones: PowerShell and Git Bash would expand it in double quotes.
  const mark = /[$`]/.test(entry) ? "'" : '"';
  return `${program} ${mark}${slashed(entry)}${mark} ${rest}`;
}

const manifest = async (folder) => {
  try {
    return JSON.parse(await readFile(path.join(folder, '.claude-plugin', 'plugin.json'), 'utf8'));
  } catch {
    return null;
  }
};

// 'absent', 'ours' or 'theirs'. `~/.claude/skills/aurora` is a name a person
// could have given a skill of their own, so the folder is only replaced or
// deleted when its manifest is the one this package ships.
export async function owner(target) {
  try {
    await stat(target);
  } catch {
    return 'absent';
  }
  const [theirs, ours] = await Promise.all([manifest(target), manifest(TEMPLATE)]);
  return theirs && ours && theirs.name === ours.name && theirs.repository === ours.repository
    ? 'ours' : 'theirs';
}

export class NotOurs extends Error {
  constructor(target) {
    super(`${target} already exists and was not put there by Aurora, so it was left alone. Move or rename it, then run: aurora setup`);
    this.target = target;
  }
}

// The shipped plugin calls `aurora`. An installed copy calls this exact Node
// and this exact file, so it works whatever PATH the agent was started with.
export async function install({ env = process.env, node = process.execPath, entry = ENTRY } = {}) {
  const target = pluginDir(env);
  if (await owner(target) === 'theirs') throw new NotOurs(target);
  await rm(target, { recursive: true, force: true });
  await mkdir(path.dirname(target), { recursive: true });
  await cp(TEMPLATE, target, { recursive: true });

  const hooksFile = path.join(target, 'hooks', 'hooks.json');
  const hooks = JSON.parse(await readFile(hooksFile, 'utf8'));
  for (const groups of Object.values(hooks.hooks || {})) {
    for (const group of groups) {
      for (const hook of group.hooks || []) {
        if (hook.command === 'aurora') {
          hook.command = node;
          hook.args = [entry, ...(hook.args || [])];
        }
      }
    }
  }
  await writeFile(hooksFile, `${JSON.stringify(hooks, null, 2)}\n`);

  const monitorsFile = path.join(target, 'monitors', 'monitors.json');
  const monitors = JSON.parse(await readFile(monitorsFile, 'utf8'));
  for (const monitor of monitors) {
    if (typeof monitor.command === 'string' && monitor.command.startsWith('aurora ')) {
      monitor.command = monitorCommand(node, entry, monitor.command.slice('aurora '.length));
    }
  }
  await writeFile(monitorsFile, `${JSON.stringify(monitors, null, 2)}\n`);
  return target;
}

// Returns the folder that was removed, or null when there was none of ours.
export async function uninstall({ env = process.env } = {}) {
  const target = pluginDir(env);
  if (await owner(target) !== 'ours') return null;
  await rm(target, { recursive: true, force: true });
  return target;
}
