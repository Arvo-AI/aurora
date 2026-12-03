// Connects Aurora to the coding agents on this machine.
//
// One mechanism works in every harness: an MCP server (mcp.js). All this file
// knows about a harness is how to add that one entry. Where the harness has
// its own `mcp add` command, that command is used, so the harness writes its
// own config in its own format. A harness that is not listed here is not left
// out: `aurora mcp-config` prints the entry, and the agent doing the install
// adds it to its own settings.
//
// Claude Code is the exception. Its plugin (plugin.js) has a monitor, which
// can hand a finding to the model with nobody typing. Nothing else can.
//
// How each entry below is known:
// - Codex: `codex mcp add` and `codex mcp remove` were run (Codex 0.172.0).
// - Cursor: the file was written and `cursor-agent mcp list` read it.
// - opencode: the entry follows its published config schema, was written to
//   its global config, and `opencode mcp list` connected to it (1.19.6). Its
//   `mcp add` command is not used: it asks questions.
// - Gemini CLI, GitHub Copilot CLI, Amp: the `mcp add` form is from each
//   vendor's documentation and has not been run by us. Their `mcp remove`
//   form is assumed to mirror it.
// Devin is left to `aurora mcp-config` on purpose: its documented `mcp add`
// writes into the project unless told otherwise, and a setup command must not
// put a file in someone's repository.

import { execFile } from 'node:child_process';
import { readFile, stat, writeFile, mkdir } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { launcherScript, which } from './exec.js';
import { SERVER_NAME } from './mcp.js';
import { ENTRY } from './plugin.js';

const TIMEOUT_MS = 20000;

const viaCommand = (id, label, bin, add, remove) => ({ id, label, bin, add, remove });

export const HARNESSES = [
  viaCommand('codex', 'Codex', 'codex',
    (server) => ['mcp', 'add', SERVER_NAME, '--', ...server],
    () => ['mcp', 'remove', SERVER_NAME]),
  viaCommand('gemini', 'Gemini CLI', 'gemini',
    (server) => ['mcp', 'add', '-s', 'user', SERVER_NAME, ...server],
    () => ['mcp', 'remove', '-s', 'user', SERVER_NAME]),
  viaCommand('copilot', 'GitHub Copilot CLI', 'copilot',
    (server) => ['mcp', 'add', SERVER_NAME, '--', ...server],
    () => ['mcp', 'remove', SERVER_NAME]),
  viaCommand('amp', 'Amp', 'amp',
    (server) => ['mcp', 'add', SERVER_NAME, '--', ...server],
    () => ['mcp', 'remove', SERVER_NAME]),
  // Cursor has no `mcp add`. Its servers are a JSON file in the home folder.
  {
    id: 'cursor',
    label: 'Cursor',
    folder: (home) => path.join(home, '.cursor'),
    file: (home) => path.join(home, '.cursor', 'mcp.json'),
    key: 'mcpServers',
    entry: ([command, ...args]) => ({ command, args }),
  },
  // opencode keeps its own shape under `mcp` in its global config.
  {
    id: 'opencode',
    label: 'opencode',
    bin: 'opencode',
    folder: (home) => path.join(home, '.config', 'opencode'),
    // opencode makes the .jsonc one for itself on first run. The first that
    // exists is used. One that holds comments is not plain JSON and is left
    // alone, because rewriting it would lose them.
    files: (home) => ['opencode.jsonc', 'opencode.json'].map((name) => path.join(home, '.config', 'opencode', name)),
    key: 'mcp',
    entry: (server) => ({ type: 'local', command: server, enabled: true }),
    seed: { $schema: 'https://opencode.ai/config.json' },
  },
];

// The command a harness starts: this exact Node and this exact file, so it
// works whatever PATH the harness gives its helpers.
export function serverCommand({ node = process.execPath, entry = ENTRY } = {}) {
  return [node, entry, 'mcp'];
}

// What to paste into a harness this file does not know.
export function manualEntry(options) {
  const [command, ...args] = serverCommand(options);
  return { mcpServers: { [SERVER_NAME]: { command, args } } };
}

const defaultRun = (file, args, env) => new Promise((resolve) => {
  execFile(file, args, { timeout: TIMEOUT_MS, env, maxBuffer: 256 * 1024 }, (error, stdout, stderr) => {
    const lines = `${stderr || ''}\n${stdout || ''}`.split('\n').map((l) => l.trim()).filter(Boolean);
    resolve({ ok: !error, detail: lines[0] ? lines[0].slice(0, 200) : '' });
  });
});

const exists = async (target) => {
  try {
    await stat(target);
    return true;
  } catch {
    return false;
  }
};

// An empty file is an empty list of servers. A file that is not JSON is left alone.
async function readServers(file) {
  let raw = '';
  try {
    raw = await readFile(file, 'utf8');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  if (!raw.trim()) return {};
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('not a JSON object');
  return parsed;
}

async function writeServers(file, config) {
  await mkdir(path.dirname(file), { recursive: true });
  await writeFile(file, `${JSON.stringify(config, null, 2)}\n`);
}

// The harness's config file: the first candidate that exists, else the last.
async function configFile(harness, home) {
  if (!harness.files) return harness.file(home);
  const candidates = harness.files(home);
  for (const candidate of candidates) {
    if (await exists(candidate)) return candidate;
  }
  return candidates[candidates.length - 1];
}

async function connectFile(harness, server, home, installed) {
  if (!installed && !(await exists(harness.folder(home)))) return null;
  const file = await configFile(harness, home);
  try {
    let current;
    try {
      current = await readServers(file);
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      throw new Error('it is not plain JSON (it may hold comments), so it was left alone');
    }
    const config = { ...(harness.seed || {}), ...current };
    config[harness.key] = { ...(config[harness.key] || {}), [SERVER_NAME]: harness.entry(server) };
    await writeServers(file, config);
    return { id: harness.id, label: harness.label, ok: true, detail: file };
  } catch (error) {
    return { id: harness.id, label: harness.label, ok: false, detail: `${file}: ${error.message}` };
  }
}

async function disconnectFile(harness, home) {
  const file = await configFile(harness, home);
  try {
    const config = await readServers(file);
    if (!config[harness.key] || !(SERVER_NAME in config[harness.key])) return false;
    delete config[harness.key][SERVER_NAME];
    await writeServers(file, config);
    return true;
  } catch {
    return false;
  }
}

// Adds the MCP server to every harness found on this machine. Never throws:
// one harness that refuses must not stop setup. Returns one row per harness
// that was found.
export async function connect({ env = process.env, home = os.homedir(), server = serverCommand(), deps = {} } = {}) {
  const find = deps.which || which;
  const script = deps.launcherScript || launcherScript;
  const run = deps.run || defaultRun;
  const rows = [];
  for (const harness of HARNESSES) {
    try {
      // A harness with a `key` is connected by editing its config file.
      if (harness.key) {
        // Only asked whether it is there, so a Windows launcher script counts.
        const installed = harness.bin
          ? Boolean(await find(harness.bin, env) || await script(harness.bin, env)) : false;
        const row = await connectFile(harness, server, home, installed);
        if (row) rows.push(row);
        continue;
      }
      const bin = await find(harness.bin, env);
      if (!bin) {
        // On Windows a harness installed by npm is a .cmd script, which is not
        // run here (exec.js). Say so: the agent doing the install can add the entry.
        const launcher = await script(harness.bin, env);
        if (launcher) {
          rows.push({
            id: harness.id,
            label: harness.label,
            ok: false,
            detail: `on Windows ${harness.bin} starts through a script (${path.basename(launcher)}), which Aurora does not run. Add the entry yourself: aurora mcp-config`,
          });
        }
        continue;
      }
      // Adding the same name twice is an error in some harnesses, so start clean.
      await run(bin, harness.remove(), env);
      const added = await run(bin, harness.add(server), env);
      rows.push({ id: harness.id, label: harness.label, ok: added.ok, detail: added.ok ? '' : added.detail });
    } catch (error) {
      rows.push({ id: harness.id, label: harness.label, ok: false, detail: String(error?.message || error).slice(0, 200) });
    }
  }
  return rows;
}

// Takes the MCP server back out of the harnesses it was added to.
export async function disconnect({ env = process.env, home = os.homedir(), ids = null, deps = {} } = {}) {
  const find = deps.which || which;
  const run = deps.run || defaultRun;
  const removed = [];
  for (const harness of HARNESSES) {
    if (ids && !ids.includes(harness.id)) continue;
    try {
      if (harness.key) {
        if (await disconnectFile(harness, home)) removed.push(harness.id);
        continue;
      }
      const bin = await find(harness.bin, env);
      if (bin && (await run(bin, harness.remove(), env)).ok) removed.push(harness.id);
    } catch {
      // nothing to take out
    }
  }
  return removed;
}
