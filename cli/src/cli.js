// Command dispatch for `aurora`.

import { readFile } from 'node:fs/promises';
import { createApi } from './api.js';
import { CLI_VERSION, apiUrl, paths, readConfig, readState } from './config.js';
import { detect, summarize } from './detect.js';
import { read as readFinding } from './findings.js';
import { sessionStart } from './hooks.js';
import { decorate, describe } from './inventory.js';
import { manualEntry, serverCommand } from './agents.js';
import { SERVER_NAME, serve } from './mcp.js';
import { render, setup, uninstall } from './setup.js';
import { watch } from './watch.js';

const HELP = `aurora ${CLI_VERSION}: Aurora on your laptop

  aurora setup [--url URL] [--token TOKEN] [--aws-profile A,B] [--kube-context X,Y]
               [--gh-owner ORG,USER] [--all-accounts] [--no-agent] [--json]
                 Find what this machine can reach, connect it to Aurora and
                 install the Claude Code plugin. Asks nothing. Safe to run again.
  aurora status [--json]   What is in scope, and whether Aurora is running.
  aurora detect [--json]   What setup would find. Sends nothing.
  aurora log [-n N]        Every command Aurora asked this laptop to run.
  aurora finding ID        The full text of one finished investigation.
  aurora claim             The link that keeps a workspace made with no account.
  aurora uninstall         Disconnect, remove the plugin and delete ~/.aurora.

  aurora mcp-config        The one entry that connects any other coding agent.

  Started by your coding agent, not by you:
  aurora mcp               The MCP server a harness starts with a session.
  aurora watch             The same engine, for Claude Code's monitor.
  aurora hook session-start
`;

const VALUE_FLAGS = new Set(['url', 'token', 'aws-profile', 'kube-context', 'gh-owner', 'name', 'n', 'agent']);

export function parse(args) {
  const options = {};
  const words = [];
  for (let i = 0; i < args.length; i += 1) {
    const token = args[i];
    if (!token.startsWith('-')) { words.push(token); continue; }
    const [name, inline] = token.replace(/^-+/, '').split('=', 2);
    const key = name.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    if (VALUE_FLAGS.has(name)) {
      options[key] = inline !== undefined ? inline : args[i += 1];
    } else {
      options[key] = true;
    }
  }
  return { words, options };
}

const print = (out, value) => out.write(typeof value === 'string' ? `${value}\n` : `${JSON.stringify(value, null, 2)}\n`);

async function status(options, { env, out }) {
  const config = await readConfig(env);
  if (config?.token_unreadable) {
    const why = 'Aurora is set up, but its token could not be read from the keychain. Unlock the keychain, or run: aurora setup';
    print(out, options.json ? { set_up: true, running: false, error: why } : why);
    return 1;
  }
  if (!config?.token) {
    print(out, options.json ? { set_up: false } : 'Aurora is not set up on this laptop. Run: aurora setup');
    return 1;
  }
  const state = await readState(env);
  const sinceMs = state.last_poll_at ? Date.now() - state.last_poll_at : null;
  let server = null;
  try {
    server = await createApi({ url: apiUrl(config, env), token: config.token, timeoutMs: 6000 }).status();
  } catch (error) {
    server = { error: error.message };
  }
  const report = {
    set_up: true,
    url: apiUrl(config, env),
    running: sinceMs !== null && sinceMs < 60000,
    last_contact_seconds_ago: sinceMs === null ? null : Math.round(sinceMs / 1000),
    scope: config.scope,
    claimed: server?.claimed ?? null,
    claim_url: server?.claimed === false ? config.claim_url || null : null,
    claim_expires_at: server?.claim_expires_at || null,
    checks: server?.checks || null,
    error: server?.error || null,
  };
  if (options.json) { print(out, report); return 0; }
  const lines = [
    `Aurora: ${report.url}`,
    report.running
      ? 'Running: this laptop answered Aurora in the last minute.'
      : `Not running: ${report.last_contact_seconds_ago === null ? 'no contact yet' : `last contact ${report.last_contact_seconds_ago}s ago`}. It runs while a coding-agent session is open.`,
    `In scope: aws ${config.scope?.aws?.profiles?.join(', ') || (config.scope?.aws?.environment ? '(environment)' : '-')}`
      + ` | kubectl ${config.scope?.kubectl?.contexts?.join(', ') || '-'}`
      + ` | gh ${config.scope?.gh?.all_owners ? 'all' : config.scope?.gh?.owners?.join(', ') || '-'}`,
  ];
  if (report.checks) lines.push(`Watching: ${report.checks.watching} checks, ${report.checks.failing} failing now.`);
  if (report.claim_url) lines.push(`Unclaimed. Keep it: ${report.claim_url}`);
  if (report.error) lines.push(`Could not reach Aurora: ${report.error}`);
  print(out, lines.join('\n'));
  return 0;
}

async function showLog(options, { env, out }) {
  let text = '';
  try {
    text = await readFile(paths(env).audit, 'utf8');
  } catch {
    print(out, 'Nothing has been asked of this laptop yet.');
    return 0;
  }
  const rows = text.trim().split('\n').slice(-(Number(options.n) || 40));
  for (const row of rows) {
    try {
      const e = JSON.parse(row);
      const what = Array.isArray(e.argv) ? e.argv.join(' ') : '(unreadable command)';
      print(out, e.decision === 'ran'
        ? `${e.at}  ran      exit ${e.exit_code}  ${e.duration_ms}ms  ${what}`
        : `${e.at}  REFUSED  ${what}\n${' '.repeat(26)}${e.reason}`);
    } catch {
      // skip a damaged line
    }
  }
  return 0;
}

export async function main(args, { env = process.env, out = process.stdout } = {}) {
  const { words, options } = parse(args);
  const [command, sub] = words;
  if (options.version || command === 'version') { print(out, CLI_VERSION); return 0; }
  if (!command || options.help || command === 'help') { print(out, HELP); return 0; }

  if (command === 'setup') {
    const result = await setup(options, { env });
    print(out, options.json ? result : render(result));
    return 0;
  }
  if (command === 'status') return status(options, { env, out });
  if (command === 'detect') {
    const found = await detect({ env });
    if (options.json) { print(out, found); return 0; }
    const config = await readConfig(env);
    print(out, summarize(found));
    if (config?.scope) {
      const view = describe(decorate(found, config.scope), config.scope);
      print(out, `\nIn scope for Aurora: ${view.runs.join('; ') || 'nothing'}`);
    }
    return 0;
  }
  if (command === 'watch') return watch({ env, out });
  if (command === 'mcp') {
    // The tools answer with what the matching command would print.
    const run = async (words) => {
      let printed = '';
      await main(words, { env, out: { write: (chunk) => { printed += chunk; } } });
      return printed.trim();
    };
    return serve({ env, command: run });
  }
  if (command === 'mcp-config') {
    if (options.json) { print(out, manualEntry()); return 0; }
    print(out, [
      `Add this MCP server to your coding agent. It is named ${SERVER_NAME} and takes no settings:`,
      '',
      JSON.stringify(manualEntry(), null, 2),
      '',
      'In a harness with an `mcp add` command, the same thing is:',
      `  <harness> mcp add ${SERVER_NAME} -- ${serverCommand().map((part) => (/\s/.test(part) ? `"${part}"` : part)).join(' ')}`,
    ].join('\n'));
    return 0;
  }
  if (command === 'hook' && sub === 'session-start') return sessionStart({ env, out });
  if (command === 'log') return showLog(options, { env, out });
  if (command === 'finding') {
    const finding = sub ? await readFinding(sub, env) : null;
    if (!finding) { print(out, 'No such finding on this laptop.'); return 1; }
    print(out, options.json ? finding
      : `${finding.title}${finding.service ? `  (${finding.service})` : ''}\n${finding.url}\n\n${finding.summary}`);
    return 0;
  }
  if (command === 'claim') {
    const config = await readConfig(env);
    print(out, config?.claim_url ? config.claim_url : 'This laptop has no claim link (it was set up with a token).');
    return 0;
  }
  if (command === 'uninstall') {
    const result = await uninstall({ env });
    print(out, options.json ? result : 'Aurora is removed from this laptop.');
    return 0;
  }
  print(out, HELP);
  return 2;
}
