// Inventory of incident-relevant tools on this machine.
// Reports names and non-secret identity fields only. No secret value is put in
// what this returns. For the tools read through their API, a login is read where
// it lives to see that it is whole (apicall.js); what is reported is its place.

import { execFile } from 'node:child_process';
import { access, readFile as fsReadFile, readdir, stat } from 'node:fs/promises';
import { constants } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { findApis } from './apicall.js';
import { TOOLS, ENV_HINTS, CONFIG_HINTS, MCP_HINTS, REPO_HINTS } from './catalog.js';

// Every tool is probed at once, and a login check (`gh auth status`,
// `aws sts get-caller-identity`) is a network call. On a busy machine 4 s was
// not enough: the check was cut off and the tool dropped out of scope silently.
const DEFAULT_TIMEOUT_MS = 10000;
const OVERALL_BUDGET_MS = 25000;
const MAX_OUTPUT_BYTES = 256 * 1024;
const VERSION_MAX_CHARS = 80;

// ---------- default (real) implementations ----------

function defaultRun(bin, args, { timeoutMs = DEFAULT_TIMEOUT_MS } = {}) {
  return new Promise((resolve) => {
    try {
      const child = execFile(
        bin,
        args,
        { timeout: timeoutMs, killSignal: 'SIGKILL', maxBuffer: MAX_OUTPUT_BYTES, encoding: 'utf8', windowsHide: true },
        (err, stdout, stderr) => {
          const timedOut = Boolean(err && err.killed && err.signal);
          const code = !err ? 0 : typeof err.code === 'number' ? err.code : null;
          resolve({ code, stdout: stdout || '', stderr: stderr || '', timedOut });
        },
      );
      child.stdin?.end(); // tools that wait on stdin must see EOF
    } catch {
      resolve({ code: null, stdout: '', stderr: '', timedOut: false });
    }
  });
}

function makeDefaultWhich(env) {
  return async (bin) => {
    const dirs = (env.PATH || '').split(path.delimiter).filter(Boolean);
    const exts = process.platform === 'win32' ? (env.PATHEXT || '.EXE;.CMD;.BAT').split(';') : [''];
    for (const dir of dirs) {
      for (const ext of exts) {
        const candidate = path.join(dir, bin + ext);
        try {
          if (!(await stat(candidate)).isFile()) continue;
          await access(candidate, constants.X_OK);
          return candidate;
        } catch {
          // not here, keep looking
        }
      }
    }
    return null;
  };
}

const defaultReadFile = (p) => fsReadFile(p, 'utf8').catch(() => null);
const defaultExists = (p) => access(p).then(() => true, () => false);
const defaultListDir = (p) => readdir(p).catch(() => []);

// ---------- guards so injected functions can never make detect() throw ----------

const FAILED_RUN = { code: null, stdout: '', stderr: '', timedOut: false };

function budgetedRun(run, timeoutMs, deadline) {
  return async (bin, args) => {
    const left = deadline - Date.now();
    if (left <= 0) return { ...FAILED_RUN, timedOut: true };
    try {
      const r = await run(bin, args, { timeoutMs: Math.min(timeoutMs, left) });
      return {
        code: typeof r?.code === 'number' ? r.code : null,
        stdout: typeof r?.stdout === 'string' ? r.stdout : '',
        stderr: typeof r?.stderr === 'string' ? r.stderr : '',
        timedOut: Boolean(r?.timedOut),
      };
    } catch {
      return FAILED_RUN;
    }
  };
}

const guard = (fn, fallback) => async (...args) => {
  try {
    const value = await fn(...args);
    return value === undefined ? fallback : value;
  } catch {
    return fallback;
  }
};

const parseJson = (text) => {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
};

const firstLine = (text) => text.split(/\r?\n/).map((l) => l.trim()).find(Boolean) || null;
const succeeded = (r) => r.code === 0 && !r.timedOut;

// ---------- per-tool enrichers ----------

function parseAwsConfig(text) {
  const profiles = new Map(); // name -> { region }
  let current = null;
  for (const raw of (text || '').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line[0] === '#' || line[0] === ';') continue;
    const section = line.match(/^\[(.+)\]$/);
    if (section) {
      const name = section[1].trim();
      if (/^(sso-session|services)\s/.test(name)) {
        current = null;
      } else {
        current = name.replace(/^profile\s+/, '');
        profiles.set(current, { region: null });
      }
      continue;
    }
    const kv = line.match(/^region\s*=\s*(\S+)/);
    if (kv && current) profiles.get(current).region = kv[1];
  }
  return profiles;
}

async function enrichAws(ctx) {
  const { run, env, home, readFile } = ctx;
  const configProfiles = parseAwsConfig(await readFile(path.join(home, '.aws', 'config')));
  const listed = await run('aws', ['configure', 'list-profiles']);
  let names = succeeded(listed) ? listed.stdout.split(/\r?\n/).map((s) => s.trim()).filter(Boolean) : [];
  if (names.length === 0) names = [...configProfiles.keys()];

  const activeName = env.AWS_PROFILE || (names.includes('default') ? 'default' : null);
  const accounts = names.map((name) => ({
    kind: 'profile',
    name,
    region: configProfiles.get(name)?.region ?? null,
    account_id: null,
    active: name === activeName,
  }));

  let signedIn = null;
  const active = accounts.find((a) => a.active);
  if (active) {
    const sts = await run('aws', ['sts', 'get-caller-identity', '--output', 'json', '--profile', active.name]);
    signedIn = succeeded(sts);
    const account = signedIn ? parseJson(sts.stdout)?.Account : null;
    active.account_id = typeof account === 'string' ? account : null;
  }
  return { signed_in: signedIn, accounts };
}

async function enrichKubectl({ run }) {
  const r = await run('kubectl', ['config', 'get-contexts', '--no-headers']);
  const accounts = [];
  if (succeeded(r)) {
    for (const line of r.stdout.split(/\r?\n/)) {
      let parts = line.trim().split(/\s+/).filter(Boolean);
      const active = parts[0] === '*';
      if (active) parts = parts.slice(1);
      const [name, cluster, , namespace] = parts;
      if (!name) continue;
      accounts.push({ kind: 'context', name, cluster: cluster ?? null, namespace: namespace ?? null, active });
    }
  }
  return { signed_in: null, accounts };
}

async function enrichGh({ run }) {
  const r = await run('gh', ['auth', 'status']);
  const text = `${r.stdout}\n${r.stderr}`;
  const accounts = [];
  const seen = new Set();
  for (const m of text.matchAll(/Logged in to (\S+) (?:account|as) (\S+)/g)) {
    const key = `${m[1]}\n${m[2]}`;
    if (seen.has(key)) continue;
    seen.add(key);
    accounts.push({ kind: 'host', name: m[1], user: m[2], active: true });
  }
  return { signed_in: accounts.length > 0, accounts };
}

async function enrichGcloud({ run }) {
  const r = await run('gcloud', ['config', 'list', '--format=json']);
  const core = succeeded(r) ? parseJson(r.stdout)?.core : null;
  const account = typeof core?.account === 'string' && core.account ? core.account : null;
  const accounts = account
    ? [{ kind: 'account', name: account, project: typeof core.project === 'string' ? core.project : null, active: true }]
    : [];
  return { signed_in: account !== null, accounts };
}

async function enrichAz({ run }) {
  // Every subscription of the login, from az's own file: no network call.
  const r = await run('az', ['account', 'list', '-o', 'json']);
  const listed = succeeded(r) ? parseJson(r.stdout) : null;
  const accounts = (Array.isArray(listed) ? listed : [])
    .filter((sub) => sub && sub.name && sub.id)
    .map((sub) => ({ kind: 'subscription', name: String(sub.name), id: String(sub.id), active: sub.isDefault === true }));
  return { signed_in: accounts.length > 0, accounts };
}

const ENRICHERS = { aws: enrichAws, kubectl: enrichKubectl, gh: enrichGh, gcloud: enrichGcloud, az: enrichAz };

// ---------- tools ----------

async function findBin(tool, which) {
  for (const bin of tool.bins) {
    const found = await which(bin);
    if (found) return { bin, path: found };
  }
  return null;
}

async function probeVersion(bin, tool, run) {
  const r = await run(bin, tool.versionArgs || ['--version']);
  if (!succeeded(r)) return null;
  // some tools (ssh -V) print the version to stderr
  const line = firstLine(r.stdout) || firstLine(r.stderr);
  return line ? line.slice(0, VERSION_MAX_CHARS) : null;
}

async function probeTool(tool, ctx) {
  const found = await findBin(tool, ctx.which);
  if (!found) return null;
  const enricher = ENRICHERS[tool.id];
  const [version, extra] = await Promise.all([
    probeVersion(found.bin, tool, ctx.run),
    enricher ? enricher(ctx).catch(() => null) : null,
  ]);
  return {
    id: tool.id,
    category: tool.category,
    label: tool.label,
    bin: found.bin,
    path: found.path,
    version,
    signed_in: extra?.signed_in ?? null,
    accounts: extra?.accounts ?? [],
  };
}

const byCategoryThenId = (a, b) => a.category.localeCompare(b.category) || a.id.localeCompare(b.id);

// ---------- env, config, MCP ----------

function collectEnvHints(env) {
  const hints = ENV_HINTS.filter(({ name }) => typeof env[name] === 'string' && env[name] !== '')
    .map(({ name, tool }) => ({ name, tool }));
  return hints.sort((a, b) => a.name.localeCompare(b.name));
}

async function collectConfigHints(home, exists) {
  const checked = await Promise.all(
    CONFIG_HINTS.map(async ({ path: rel, tool }) => ((await exists(path.join(home, rel))) ? { path: `~/${rel}`, tool } : null)),
  );
  return checked.filter(Boolean).sort((a, b) => a.path.localeCompare(b.path));
}

function mcpToolFor(name) {
  return MCP_HINTS.find((h) => h.match.test(name))?.tool ?? null;
}

const serverNames = (obj) =>
  obj && typeof obj === 'object' && !Array.isArray(obj) ? Object.keys(obj) : [];

async function collectMcpServers({ home, cwd, readFile }) {
  const [claude, cursor, project] = await Promise.all([
    readFile(path.join(home, '.claude.json')),
    readFile(path.join(home, '.cursor', 'mcp.json')),
    readFile(path.join(cwd, '.mcp.json')),
  ]);
  const claudeJson = claude ? parseJson(claude) : null;
  const claudeNames = [...serverNames(claudeJson?.mcpServers)];
  if (claudeJson?.projects && typeof claudeJson.projects === 'object') {
    for (const proj of Object.values(claudeJson.projects)) claudeNames.push(...serverNames(proj?.mcpServers));
  }
  const sources = [
    ['claude-code', claudeNames],
    ['cursor', serverNames((cursor ? parseJson(cursor) : null)?.mcpServers)],
    ['project', serverNames((project ? parseJson(project) : null)?.mcpServers)],
  ];
  const seen = new Set();
  const out = [];
  for (const [agent, names] of sources) {
    for (const name of names) {
      const key = `${agent}\n${name}`;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push({ agent, name, tool: mcpToolFor(name) });
    }
  }
  return out;
}

// ---------- repo ----------

async function findRepoRoot(cwd, home, exists) {
  let dir = path.resolve(cwd);
  for (;;) {
    if (dir === home) return null;
    if (await exists(path.join(dir, '.git'))) return dir;
    const parent = path.dirname(dir);
    if (parent === dir) return null;
    dir = parent;
  }
}

// In a linked worktree `.git` is a file pointing into <main>/.git/worktrees/<name>.
async function readGitConfig(root, readFile) {
  const direct = await readFile(path.join(root, '.git', 'config'));
  if (direct) return direct;
  const pointer = (await readFile(path.join(root, '.git')))?.match(/^gitdir:\s*(.+)$/m)?.[1]?.trim();
  if (!pointer) return null;
  const gitdir = path.resolve(root, pointer);
  const common = path.basename(path.dirname(gitdir)) === 'worktrees' ? path.dirname(path.dirname(gitdir)) : gitdir;
  return readFile(path.join(common, 'config'));
}

function originUrl(configText) {
  let inOrigin = false;
  for (const raw of (configText || '').split(/\r?\n/)) {
    const line = raw.trim();
    const section = line.match(/^\[(.+)\]$/);
    if (section) {
      inOrigin = /^remote\s+"origin"$/.test(section[1].trim());
      continue;
    }
    const url = inOrigin ? line.match(/^url\s*=\s*(.+)$/) : null;
    if (url) return url[1].trim();
  }
  return null;
}

// Returns host and owner/name only. Any user:password@ in the URL is dropped.
function parseRemote(url) {
  if (!url) return { remote_host: null, remote_slug: null };
  const m =
    url.match(/^[a-z][a-z+.-]*:\/\/(?:[^/]*@)?([^/:@]+)(?::\d+)?\/(.+?)(?:\.git)?\/?$/i) ||
    url.match(/^(?:[^@\s/]+@)?([^:/\s]+):(?!\/)(.+?)(?:\.git)?\/?$/);
  return m ? { remote_host: m[1], remote_slug: m[2] } : { remote_host: null, remote_slug: null };
}

async function repoHints(root, listDir, exists) {
  const entries = await listDir(root);
  const names = new Set(entries);
  const hints = [];
  for (const rule of REPO_HINTS) {
    let hit = (rule.names || []).some((n) => names.has(n)) || (rule.exts || []).some((e) => entries.some((n) => n.endsWith(e)));
    for (const rel of rule.paths || []) {
      if (!hit && (await exists(path.join(root, rel)))) hit = true;
    }
    if (hit) hints.push(rule.hint);
  }
  return hints.sort((a, b) => a.localeCompare(b));
}

async function collectRepo({ cwd, home, readFile, exists, listDir }) {
  const root = await findRepoRoot(cwd, home, exists);
  if (!root) return null;
  const [config, hints] = await Promise.all([readGitConfig(root, readFile), repoHints(root, listDir, exists)]);
  return { ...parseRemote(originUrl(config)), hints };
}

// ---------- public API ----------

export async function detect(options = {}) {
  const env = options.env ?? process.env;
  const cwd = options.cwd ?? process.cwd();
  const home = options.home ?? os.homedir();
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const now = options.now ?? (() => new Date());

  const result = {
    schema: 1,
    collected_at: null,
    host: { platform: os.platform(), arch: os.arch(), node: process.version },
    tools: [],
    // Tools read through their own API with a login found here: names and
    // where the login is, never its value (apicall.js).
    apis: [],
    env_hints: [],
    config_hints: [],
    mcp_servers: [],
    repo: null,
  };
  try {
    result.collected_at = now().toISOString();
  } catch {
    result.collected_at = new Date().toISOString();
  }

  const ctx = {
    env,
    cwd,
    home,
    run: budgetedRun(options.run ?? defaultRun, timeoutMs, Date.now() + OVERALL_BUDGET_MS),
    which: guard(options.which ?? makeDefaultWhich(env), null),
    readFile: guard(options.readFile ?? defaultReadFile, null),
    exists: guard(options.exists ?? defaultExists, false),
    listDir: guard(options.listDir ?? defaultListDir, []),
  };

  const [tools, apis, configHints, mcpServers, repo] = await Promise.all([
    Promise.all(TOOLS.map((t) => probeTool(t, ctx).catch(() => null))),
    (options.findApis ?? findApis)({
      env,
      home,
      // A caller that supplies its own file reader or program runner is not
      // asking about this machine, so the person's shell is not started for it.
      deps: { readFile: options.readFile, noShell: Boolean(options.run || options.readFile) },
    }).catch(() => []),
    collectConfigHints(home, ctx.exists).catch(() => []),
    collectMcpServers(ctx).catch(() => []),
    collectRepo(ctx).catch(() => null),
  ]);

  result.tools = tools.filter(Boolean).sort(byCategoryThenId);
  result.apis = apis;
  result.config_hints = configHints;
  result.mcp_servers = mcpServers;
  result.repo = repo;
  try {
    result.env_hints = collectEnvHints(env);
  } catch {
    result.env_hints = [];
  }
  return result;
}

function identityOf(tool) {
  const active = tool.accounts.filter((a) => a.active);
  if (active.length === 0) return tool.signed_in === false ? 'not signed in' : null;
  const parts = active.map((a) => {
    switch (a.kind) {
      case 'profile': return a.account_id ? `${a.name}, account ${a.account_id}` : a.name;
      case 'context': return a.namespace ? `${a.name}, ns ${a.namespace}` : a.name;
      case 'host': return `${a.user}@${a.name}`;
      case 'account': return a.project ? `${a.name}, project ${a.project}` : a.name;
      default: return a.name;
    }
  });
  const note = tool.signed_in === false ? ' (not signed in)' : '';
  return parts.join('; ') + note;
}

export function summarize(inventory) {
  const lines = [];
  const inv = inventory || {};
  const tools = Array.isArray(inv.tools) ? inv.tools : [];
  lines.push(`Tools found: ${tools.length}${inv.host ? ` (${inv.host.platform} ${inv.host.arch})` : ''}`);

  const byCategory = new Map();
  for (const t of tools) {
    if (!byCategory.has(t.category)) byCategory.set(t.category, []);
    byCategory.get(t.category).push(t);
  }
  for (const [category, list] of byCategory) {
    const items = list.map((t) => {
      const who = identityOf(t);
      return who ? `${t.id} [${who}]` : t.id;
    });
    lines.push(`  ${category}: ${items.join(', ')}`);
  }

  const envTools = [...new Set((inv.env_hints || []).map((h) => h.tool))];
  if (envTools.length) lines.push(`Env vars set for: ${envTools.join(', ')}`);
  const configTools = [...new Set((inv.config_hints || []).map((h) => h.tool))];
  if (configTools.length) lines.push(`Config files for: ${configTools.join(', ')}`);
  const mcp = inv.mcp_servers || [];
  if (mcp.length) lines.push(`MCP servers: ${mcp.length} (${[...new Set(mcp.map((m) => m.name))].slice(0, 8).join(', ')})`);
  if (inv.repo) {
    const where = inv.repo.remote_host ? `${inv.repo.remote_host}/${inv.repo.remote_slug}` : 'no origin remote';
    const hints = inv.repo.hints?.length ? `; ${inv.repo.hints.join(', ')}` : '';
    lines.push(`Repo: ${where}${hints}`);
  }
  return lines.slice(0, 24).join('\n');
}
