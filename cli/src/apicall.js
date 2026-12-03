// Makes one listed request to a tool's web API with the login found on this
// laptop, and finds which tools have a login here.
//
// A login is read where it already lives: a variable the engineer exports, or
// the file the tool's own CLI keeps. It is read when a request is made, used
// for that request, and never written anywhere or sent to Aurora. What Aurora
// is told is which tools have one, and the names of the variables or files it
// was found in.

import { spawn } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { APIS } from './apirules.js';

const MAX_BYTES = 512 * 1024;
const SHELL_TIMEOUT_MS = 6000;
const SHELL_KEEP_MS = 10 * 60 * 1000;
const SHELLS = new Set(['sh', 'bash', 'zsh', 'fish', 'dash', 'ksh']);

// ---------------------------------------------------------------- where a login is

// A coding agent started from the Dock does not have what the engineer's shell
// exports. So a variable this process does not have is asked of their login
// shell: the names only, printed between two marks. The answer is kept in
// memory for a few minutes and nowhere else.
const fromShell = { at: 0, names: '', values: {} };

function askShell(names, env) {
  return new Promise((resolve) => {
    const shell = env.SHELL || '';
    if (os.platform() === 'win32' || !path.isAbsolute(shell) || !SHELLS.has(path.basename(shell))) {
      resolve({});
      return;
    }
    const lines = names.map((name) => `printf '%s=%s\\n' ${name} "$${name}"`).join('; ');
    const script = `printf '\\n__AURORA_BEGIN__\\n'; ${lines}; printf '__AURORA_END__\\n'`;
    let child;
    try {
      child = spawn(shell, ['-ilc', script], { env, stdio: ['ignore', 'pipe', 'ignore'], windowsHide: true });
    } catch {
      resolve({});
      return;
    }
    let out = '';
    const timer = setTimeout(() => child.kill('SIGKILL'), SHELL_TIMEOUT_MS);
    child.stdout.on('data', (chunk) => { if (out.length < 256 * 1024) out += chunk; });
    child.on('error', () => { clearTimeout(timer); resolve({}); });
    child.on('close', () => {
      clearTimeout(timer);
      const values = {};
      const begin = out.lastIndexOf('__AURORA_BEGIN__');
      const end = out.lastIndexOf('__AURORA_END__');
      if (begin >= 0 && end > begin) {
        for (const line of out.slice(begin, end).split('\n')) {
          const at = line.indexOf('=');
          const name = line.slice(0, at);
          if (at > 0 && names.includes(name) && line.length > at + 1) values[name] = line.slice(at + 1).trim();
        }
      }
      resolve(values);
    });
  });
}

const ALL_ENV_NAMES = [...new Set(Object.values(APIS)
  .flatMap((api) => Object.values(api.needs).flatMap((need) => need.env || [])))]
  .filter((name) => /^[A-Z][A-Z0-9_]*$/.test(name));

async function shellValues(env, deps) {
  if (deps.shellEnv) return deps.shellEnv(ALL_ENV_NAMES, env);
  if (deps.noShell || env.AURORA_NO_SHELL_ENV) return {};
  const key = String(env.SHELL || '');
  if (fromShell.names !== key || Date.now() - fromShell.at > SHELL_KEEP_MS) {
    fromShell.values = await askShell(ALL_ENV_NAMES, env);
    fromShell.at = Date.now();
    fromShell.names = key;
  }
  return fromShell.values;
}

// `[section]` then `key = value` lines, as sentry-cli and others write them.
function fromIni(text, section, key) {
  let inside = false;
  for (const raw of String(text).split('\n')) {
    const line = raw.trim();
    const head = /^\[([^\]]+)\]$/.exec(line);
    if (head) { inside = head[1].trim() === section; continue; }
    if (!inside || line.startsWith('#') || line.startsWith(';')) continue;
    const at = line.indexOf('=');
    if (at > 0 && line.slice(0, at).trim() === key) {
      return line.slice(at + 1).trim().replace(/^["']|["']$/g, '');
    }
  }
  return '';
}

// `key: value` at the start of a line: a setting at the top of a YAML file,
// not one inside a profile further down.
function fromYamlTop(text, key) {
  for (const raw of String(text).split('\n')) {
    if (!raw.startsWith(`${key}:`)) continue;
    return raw.slice(key.length + 1).split(' #', 1)[0].trim().replace(/^["']|["']$/g, '');
  }
  return '';
}

async function fromFile(source, home, deps) {
  let text;
  try {
    text = await (deps.readFile || readFile)(path.join(home, source.path), 'utf8');
  } catch {
    return '';
  }
  if (source.format === 'ini') return fromIni(text, source.section, source.key);
  if (source.format === 'yaml-top') return fromYamlTop(text, source.key);
  return '';
}

// One named value of a tool's login: its value and where it was found.
async function find(need, { env, home, deps }) {
  for (const name of need.env || []) {
    if (typeof env[name] === 'string' && env[name]) return { value: env[name], from: `the variable ${name}` };
  }
  if (need.env?.length) {
    const exported = await shellValues(env, deps);
    for (const name of need.env) {
      if (exported[name]) return { value: exported[name], from: `the variable ${name} (from your shell)` };
    }
  }
  if (need.file) {
    const value = await fromFile(need.file, home, deps);
    if (value) return { value, from: `~/${need.file.path}` };
  }
  if (need.default !== undefined) return { value: need.default, from: 'the default' };
  return null;
}

// An address from the laptop's own settings: http or https, a host, no login
// and nothing after the path.
function address(value) {
  let text = String(value).trim();
  if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) text = `https://${text}`;
  let url;
  try {
    url = new URL(text);
  } catch {
    return null;
  }
  if ((url.protocol !== 'https:' && url.protocol !== 'http:') || url.username || url.password
      || url.search || url.hash) return null;
  return `${url.origin}${url.pathname.replace(/\/+$/, '')}`;
}

// Everything one tool needs, or what is missing. Values stay in the result of
// this call; nothing is cached or logged.
export async function login(name, { env = process.env, home = os.homedir(), deps = {} } = {}) {
  const api = APIS[name];
  const values = {};
  const from = {};
  const missing = [];
  for (const [key, need] of Object.entries(api.needs)) {
    const found = await find(need, { env, home, deps });
    if (!found) {
      if (!need.optional) missing.push(`${key} (${(need.env || []).join(' or ') || `~/${need.file?.path}`})`);
      continue;
    }
    let value = need.first_of_list ? found.value.split(',')[0].trim() : found.value;
    // A header value must be one plain line whatever a file or a variable held.
    if (/[\r\n\0]/.test(value)) { missing.push(`${key} (it has a line break in it)`); continue; }
    if (need.scheme && !need.scheme.unless_starts.some((start) => value.startsWith(start))) {
      value = need.scheme.add + value;
    }
    values[key] = value;
    from[key] = found.from;
  }
  if (missing.length) return { ok: false, missing, from };

  let base;
  if (typeof api.base === 'string') {
    base = api.base.replace(/\{([a-z_]+)\}/g, (_, key) => values[key] ?? '');
  } else {
    base = api.base.map[String(values[api.base.by] || '').toLowerCase()] || '';
  }
  base = base ? address(base) : null;
  if (!base) return { ok: false, missing: ['a usable address'], from };
  const url = new URL(base);
  if (api.hosts && (url.protocol !== 'https:' || !api.hosts.includes(url.hostname))) {
    return { ok: false, missing: [`an address of ${api.label} itself (found ${url.hostname})`], from };
  }
  return { ok: true, values, from, base };
}

// Which tools have a login on this laptop. No value leaves this function:
// only where each was found, and the few settings that are not secrets and
// that Aurora needs to write a request (a site, an organization, an address).
export async function findApis({ env = process.env, home = os.homedir(), deps = {} } = {}) {
  const found = [];
  for (const [id, api] of Object.entries(APIS)) {
    const result = await login(id, { env, home, deps }).catch(() => null);
    if (!result?.ok) continue;
    const tell = {};
    for (const [key, need] of Object.entries(api.needs)) {
      if (need.tell && !need.secret && result.values[key]) tell[key] = String(result.values[key]).slice(0, 200);
    }
    const secrets = Object.entries(api.needs).filter(([, need]) => need.secret).map(([key]) => result.from[key]);
    found.push({ id, label: api.label, host: new URL(result.base).host, login_from: secrets, settings: tell });
  }
  return found;
}

// ---------------------------------------------------------------- the request

const fill = (template, values) => template.replace(/\{([a-z_]+)\}/g, (_, key) => values[key] ?? '');

async function readCapped(response) {
  const chunks = [];
  let size = 0;
  let truncated = false;
  if (response.body) {
    for await (const chunk of response.body) {
      const room = MAX_BYTES - size;
      if (room <= 0) { truncated = true; break; }
      chunks.push(chunk.length > room ? chunk.subarray(0, room) : chunk);
      if (chunk.length > room) truncated = true;
      size += chunk.length;
    }
  }
  return { text: Buffer.concat(chunks).toString('utf8'), truncated };
}

// `request` is what apirules.parse returned. Resolves with the same shape a
// program's run does; `refused` is set when no request was made.
export async function call(request, { env = process.env, home = os.homedir(), timeoutMs = 60000, deps = {} } = {}) {
  const started = Date.now();
  const done = (fields) => ({
    exit_code: null, stdout: '', stderr: '', timed_out: false, truncated: false,
    duration_ms: Date.now() - started, ...fields,
  });
  const { api, rule, method, data } = request;
  const found = await login(request.name, { env, home, deps });
  if (!found.ok) {
    return done({ refused: `this laptop has no complete ${api.label} login: missing ${found.missing.join(', ')}` });
  }
  const url = new URL(found.base + request.path);
  const base = new URL(found.base);
  // Built from this laptop's address and a checked path; this is the check that it stayed there.
  if (url.origin !== base.origin || url.username || url.password
      || !url.pathname.startsWith(base.pathname === '/' ? '/' : `${base.pathname}/`)) {
    return done({ refused: 'the request would not go to the address this laptop has for the tool' });
  }

  const headers = { Accept: 'application/json', 'User-Agent': 'aurora-sre' };
  for (const [key, template] of Object.entries(api.headers || {})) headers[key] = fill(template, found.values);
  if (api.basic) {
    const pair = api.basic.map((template) => fill(template, found.values)).join(':');
    headers.Authorization = `Basic ${Buffer.from(pair, 'utf8').toString('base64')}`;
  }
  let body;
  if (rule.body === 'spl') {
    body = new URLSearchParams({ ...Object.fromEntries(Object.entries(data).map(([k, v]) => [k, String(v)])), output_mode: 'json' }).toString();
    headers['Content-Type'] = 'application/x-www-form-urlencoded';
  } else if (rule.body) {
    body = JSON.stringify(data);
    headers['Content-Type'] = 'application/json';
  }

  let response;
  try {
    response = await (deps.fetch || fetch)(url, {
      method, headers, body, redirect: 'manual', signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (error) {
    const timedOut = error?.name === 'TimeoutError' || error?.name === 'AbortError';
    const why = error?.cause?.code || error?.code || error?.name || 'failed';
    return done({ exit_code: 1, timed_out: timedOut, stderr: `the request to ${url.host} did not complete: ${why}` });
  }
  if (response.status >= 300 && response.status < 400) {
    // Following it could carry the login to another address.
    return done({ exit_code: 1, stderr: `HTTP ${response.status}: ${url.host} answered with a redirect, which is not followed` });
  }
  const { text, truncated } = await readCapped(response).catch(() => ({ text: '', truncated: false }));
  if (response.status >= 200 && response.status < 300) return done({ exit_code: 0, stdout: text, truncated });
  return done({ exit_code: 1, stderr: `HTTP ${response.status} from ${url.host}: ${text.slice(0, 2000)}`, truncated });
}
