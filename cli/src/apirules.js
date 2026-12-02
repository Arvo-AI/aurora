// What this laptop will ask a tool's web API for Aurora: one listed read.
//
// Some tools have no command-line program on a laptop, only a token: Datadog,
// Sentry, Splunk. For those, the laptop itself makes the request, with the
// token it finds here, and returns the answer. Aurora never sees the token.
//
// A request is written `api NAME METHOD PATH [--data JSON]`. It names a tool
// and a path, never a full address: where requests go comes from this laptop's
// own settings. Only the requests listed for the tool in apis.json are made.
// The server holds the same list and the same rules
// (server/services/laptop/apirules.py); both run the cases in
// cli/test/vectors.json.

import { readFileSync } from 'node:fs';

export const PROGRAM = 'api';
export const SPEC = JSON.parse(readFileSync(new URL('./apis.json', import.meta.url), 'utf8'));
export const APIS = SPEC.apis;

const MAX_PATH = 4096;
const MAX_BODY = 8000;
const MAX_SEARCH = 8000;

const short = (text, n = 40) => String(text).slice(0, n);

// Splunk search commands that only read. A search may write (outputlookup,
// collect), send (sendemail), delete, or run another search by name
// (savedsearch, map, macros), so a command that is not on this list is
// refused, whatever it is.
export const SPL_READS = new Set([
  'search', 'where', 'stats', 'eval', 'table', 'fields', 'head', 'tail', 'sort', 'dedup', 'rex',
  'regex', 'timechart', 'chart', 'top', 'rare', 'rename', 'bin', 'bucket', 'spath', 'tstats',
  'metadata', 'eventcount', 'lookup', 'inputlookup', 'join', 'append', 'appendcols', 'appendpipe',
  'transaction', 'fillnull', 'filldown', 'mvexpand', 'mvcombine', 'makemv', 'nomv', 'convert',
  'eventstats', 'streamstats', 'addtotals', 'addcoltotals', 'datamodel', 'union', 'multisearch',
  'foreach', 'xyseries', 'untable', 'iplocation', 'addinfo', 'reverse', 'uniq', 'format', 'return',
  'mstats', 'mcatalog', 'fieldsummary', 'replace', 'strcat', 'rangemap', 'accum', 'delta',
  'makeresults',
]);

// Every command of a search: the first word, and the word after each pipe and
// each opening bracket (a subsearch), outside quotes.
export function splRejection(search) {
  if (typeof search !== 'string' || !search.trim()) return 'a search is needed';
  if (search.length > MAX_SEARCH) return 'the search is too long';
  if (search.includes('`')) return 'macros are refused: write the search out';
  let quoted = false;
  let expecting = true;
  for (let i = 0; i < search.length; i += 1) {
    const c = search[i];
    if (quoted) {
      if (c === '\\') i += 1;
      else if (c === '"') quoted = false;
      continue;
    }
    if (c === '|' || c === '[') { expecting = true; continue; }
    if (!expecting) {
      if (c === '"') quoted = true;
      continue;
    }
    if (c === ' ' || c === '\t' || c === '\n' || c === '\r') continue;
    const word = /^[A-Za-z_][A-Za-z0-9_]*/.exec(search.slice(i));
    if (!word) return 'the search could not be read: start it, and each part after a |, with a command';
    const command = word[0].toLowerCase();
    if (!SPL_READS.has(command)) {
      return `'${short(command, 24)}' is not a reading search command this laptop runs`;
    }
    i += word[0].length - 1;
    expecting = false;
  }
  return expecting ? 'the search ends where a command should be' : '';
}

// A path is plain: printable, no way out of where it starts, and no escape
// that hides a dot, a slash or another escape.
function pathRejection(path, api) {
  if (typeof path !== 'string' || !path.startsWith('/')) return 'the path starts with /: it is a path, not a full address';
  if (path.length > MAX_PATH) return 'the path is too long';
  if (!/^[\x21-\x7e]+$/.test(path)) return 'the path has a space or a character that is not plain text: encode it';
  if (path.includes('#') || path.includes('\\')) return 'the path may not contain # or a backslash';
  const plain = path.split('?', 1)[0];
  if (plain.includes('..') || plain.includes('//')) return 'the path may not contain .. or //';
  for (const escape of plain.match(/%.{0,2}/g) || []) {
    if (!/^%[0-9a-fA-F]{2}$/.test(escape)) return 'the path has a broken % escape';
    const code = parseInt(escape.slice(1), 16);
    if (code === 0x2e || code === 0x5c || code === 0x25 || code < 0x20 || code === 0x7f) {
      return 'the path has an escape that hides a dot, a backslash or another escape';
    }
    if (code === 0x2f && !api.encoded_slash) return 'the path has an escaped slash';
  }
  return '';
}

const trimmed = (path) => (path.length > 1 && path.endsWith('/') ? path.slice(0, -1) : path);

// `{name}` is one part of the path, `{name*}` is one or more.
export function matches(pattern, plain) {
  const want = trimmed(pattern).split('/').slice(1);
  const have = trimmed(plain).split('/').slice(1);
  const walk = (w, h) => {
    if (w === want.length) return h === have.length;
    const part = want[w];
    if (/^\{[a-z_]+\*\}$/.test(part)) {
      for (let take = 1; h + take <= have.length; take += 1) {
        if (have.slice(h, h + take).every(Boolean) && walk(w + 1, h + take)) return true;
      }
      return false;
    }
    if (h >= have.length || !have[h]) return false;
    if (/^\{[a-z_]+\}$/.test(part)) return walk(w + 1, h + 1);
    return part === have[h] && walk(w + 1, h + 1);
  };
  return walk(0, 0);
}

function bodyRejection(kind, data) {
  if (kind === 'graphql-read') {
    const extra = Object.keys(data).filter((key) => key !== 'query' && key !== 'variables');
    if (extra.length) return `a query takes "query" and "variables", not "${short(extra[0], 24)}"`;
    if (typeof data.query !== 'string' || !data.query.trim()) return 'the body needs a "query"';
    if (/\b(mutation|subscription)\b/i.test(data.query)) return 'only queries are sent: a mutation changes data';
    return '';
  }
  if (kind === 'spl') {
    const allowed = ['search', 'earliest_time', 'latest_time', 'count'];
    const extra = Object.keys(data).filter((key) => !allowed.includes(key));
    if (extra.length) return `a search takes ${allowed.join(', ')}, not "${short(extra[0], 24)}"`;
    for (const key of allowed.slice(1)) {
      if (!(key in data)) continue;
      const value = data[key];
      if ((typeof value !== 'string' && typeof value !== 'number') || !/^[\w@:.+-]{1,64}$/.test(String(value))) {
        return `"${key}" is not a time or a number`;
      }
    }
    return splRejection(data.search);
  }
  return '';
}

// args is everything after `api`. Returns { problem } or the request to make:
// { name, api, rule, method, path, data }.
export function parse(args) {
  if (!Array.isArray(args) || (args.length !== 3 && args.length !== 5)) {
    return { problem: 'write it as: api NAME METHOD PATH, with --data JSON after it for a search' };
  }
  const [name, method, path] = args;
  if (!Object.hasOwn(APIS, name)) {
    return { problem: `'${short(name, 24)}' is not a tool this laptop reads through its API (known: ${Object.keys(APIS).join(', ')})` };
  }
  const api = APIS[name];
  if (method !== 'GET' && method !== 'POST') return { problem: 'the method is GET, or POST for a listed search' };
  const badPath = pathRejection(path, api);
  if (badPath) return { problem: badPath };
  const plain = path.split('?', 1)[0];
  for (const pattern of api.deny || []) {
    if (new RegExp(pattern, 'i').test(plain)) return { problem: 'that path holds credentials or security settings' };
  }
  const rule = api.reads.find((r) => r.method === method && matches(r.path, plain));
  if (!rule) {
    return { problem: `${method} ${short(plain, 60)} is not a request this laptop makes to ${api.label}. `
      + `It makes: ${api.reads.map((r) => `${r.method} ${r.path}`).join('; ')}` };
  }
  if (!rule.body) {
    return args.length === 3 ? { name, api, rule, method, path, data: null }
      : { problem: 'this request takes no --data' };
  }
  if (args.length !== 5 || args[3] !== '--data') return { problem: 'this request needs --data with a JSON body' };
  if (args[4].length > MAX_BODY) return { problem: 'the body is too long' };
  let data;
  try {
    data = JSON.parse(args[4]);
  } catch {
    return { problem: 'the body after --data is not JSON' };
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return { problem: 'the body is a JSON object' };
  const badBody = bodyRejection(rule.body, data);
  if (badBody) return { problem: badBody };
  return { name, api, rule, method, path, data };
}

// Why `api ...` is refused, or ''.
export function apiRejection(args) {
  return parse(args).problem || '';
}
