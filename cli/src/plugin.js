// Puts Aurora into Claude Code as a plugin in the personal skills folder.
//
// A folder under ~/.claude/skills that has a .claude-plugin/plugin.json loads
// in every session with nothing else to configure, and deleting the folder
// removes it completely. Nothing is added to a shell startup file and no
// service is registered with the operating system.

import { cp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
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

// The shipped plugin calls `aurora`. An installed copy calls this exact Node
// and this exact file, so it works whatever PATH the agent was started with.
export async function install({ env = process.env, node = process.execPath, entry = ENTRY } = {}) {
  const target = pluginDir(env);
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
      monitor.command = `${quote(node)} ${quote(entry)} ${monitor.command.slice('aurora '.length)}`;
    }
  }
  await writeFile(monitorsFile, `${JSON.stringify(monitors, null, 2)}\n`);
  return target;
}

export async function uninstall({ env = process.env } = {}) {
  const target = pluginDir(env);
  await rm(target, { recursive: true, force: true });
  return target;
}
