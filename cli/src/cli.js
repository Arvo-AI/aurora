// Command dispatch for `aurora`.

import { readFile } from 'node:fs/promises';
import { createApi } from './api.js';
import { CLI_VERSION, apiUrl, paths, readConfig, readState } from './config.js';
import { detect, summarize } from './detect.js';
import { full as fullFinding, read as readFinding } from './findings.js';
import { sessionStart } from './hooks.js';
import { decorate, describe } from './inventory.js';
import { manualEntry, serverCommand } from './agents.js';
import { SERVER_NAME, serve } from './mcp.js';
import { answered } from './engine.js';
import { api, ask } from './person.js';
import { connect, render, renderUninstall, setup, uninstall } from './setup.js';
import { watch } from './watch.js';

const HELP = `aurora ${CLI_VERSION}: Aurora on your laptop

  aurora setup [--url URL] [--token TOKEN] [--aws-profile A,B] [--kube-context X,Y]
               [--gh-owner ORG,USER] [--gcloud-project ID,ID] [--az-subscription NAME,NAME]
               [--without NAME,NAME] [--all-accounts] [--no-agent] [--json]
                 Find what this machine can reach, connect it to Aurora and
                 install the Claude Code plugin. Asks nothing. Safe to run again.
  aurora status [--json]   What is in scope, and whether Aurora is running.
  aurora watch             Connect this laptop now, until stopped. Your coding agent
                           starts it with each session; run it to connect before that.
  aurora detect [--json]   What setup would find. Sends nothing.
  aurora log [-n N]        Every command Aurora asked this laptop to run.
  aurora finding ID        The full text of one finished investigation.
  aurora claim             A fresh link that keeps a workspace made with no account.
  aurora uninstall         Disconnect, remove the plugin and delete ~/.aurora.

  Use Aurora yourself, with your own key (AURORA_API_KEY, AURORA_API_URL):
  aurora ask "..." [--mode agent] [--session ID]   Ask Aurora. In agent mode it may act on your infrastructure.
  aurora api METHOD /path [-d JSON]                Anything the web app does. Your role applies.

  aurora mcp-config        The one entry that connects any other coding agent.

  Started by your coding agent, not by you:
  aurora mcp               The MCP server a harness starts with a session.
  aurora hook session-start
`;

const VALUE_FLAGS = new Set(['url', 'token', 'aws-profile', 'kube-context', 'gh-owner', 'gcloud-project',
  'az-subscription', 'd', 'mode', 'session', 'without', 'name', 'n', 'agent', 'follow']);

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

// A name Aurora sent, cut down to what is safe to print in a terminal and
// inside a coding agent: one line, no control characters, no markup.
function plain(value) {
  if (typeof value !== 'string') return '';
  return value.replace(/[^\p{L}\p{N} ._@+'-]/gu, '').trim().slice(0, 80);
}

// The link that makes a workspace made with no account someone's. It is asked
// for each time and never kept on disk: it works for an hour, and a new one
// stops the one before it.
async function claim(options, { env, out, deps = {} }) {
  const config = await readConfig(env);
  if (!config?.token) {
    print(out, options.json ? { set_up: false } : 'Aurora is not set up on this laptop. Run: aurora setup');
    return 1;
  }
  try {
    const link = await (deps.createApi || createApi)({ url: apiUrl(config, env), token: config.token, timeoutMs: 6000 }).claimLink();
    if (options.json) { print(out, link); return 0; }
    const until = typeof link.claim_link_expires_at === 'string'
      ? ` (works until ${link.claim_link_expires_at.slice(11, 16)} UTC; run aurora claim again for a new one)` : '';
    print(out, `Open this to get to this workspace in Aurora${until}:\n${link.claim_url}\n`
      + 'Signed out, it signs you in to the workspace, where you add your email to keep it. '
      + 'Signed in to an Aurora account, it puts the laptop in that account.');
    return 0;
  } catch (error) {
    if (error.code === 'NOT_UNCLAIMED') {
      print(out, options.json ? { claimed: true }
        : 'Nothing to claim: this laptop\'s workspace already belongs to an account. See: aurora status');
      return 0;
    }
    print(out, options.json ? { error: error.message } : `Could not get a claim link: ${error.message}`);
    return 1;
  }
}

async function status(options, { env, out, deps = {} }) {
  const config = await readConfig(env);
  if (config?.token_unreadable) {
    const why = 'Aurora is set up, but its token could not be read from the keychain. Unlock the keychain and try again.';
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
    server = await (deps.createApi || createApi)({ url: apiUrl(config, env), token: config.token, timeoutMs: 6000 }).status();
  } catch (error) {
    server = { error: error.message };
  }
  const report = {
    set_up: true,
    url: apiUrl(config, env),
    running: await answered(env),
    last_contact_seconds_ago: sinceMs === null ? null : Math.round(sinceMs / 1000),
    scope: config.scope,
    claimed: server?.claimed ?? null,
    // Where Aurora says this laptop is, and whose it is. Shown so that a claim
    // nobody at this laptop made does not go unseen.
    org: plain(server?.org),
    owner: plain(server?.owner),
    shared: server?.shared === true,
    claim_expires_at: server?.claim_expires_at || null,
    checks: server?.checks || null,
    error: server?.error || null,
  };
  if (options.json) { print(out, report); return 0; }
  const lines = [
    `Aurora: ${report.url}`,
    report.running
      ? 'Running: this laptop answered Aurora in the last minute.'
      : `Not running: ${report.last_contact_seconds_ago === null ? 'no contact yet' : `last contact ${report.last_contact_seconds_ago}s ago`}. It runs while a coding-agent session is open. To connect now: aurora watch (leave it running).`,
    `In scope: aws ${config.scope?.aws?.profiles?.join(', ') || (config.scope?.aws?.environment ? '(environment)' : '-')}`
      + ` | kubectl ${config.scope?.kubectl?.contexts?.join(', ') || '-'}`
      + ` | gh ${config.scope?.gh?.all_owners ? 'all' : config.scope?.gh?.owners?.join(', ') || '-'}`,
  ];
  if (report.checks) lines.push(`Watching: ${report.checks.watching} checks, ${report.checks.failing} failing now.`);
  if (report.claimed === true && (report.org || report.owner)) {
    lines.push(`Belongs to: ${report.org ? `the organization "${report.org}"` : 'an organization'}${report.owner ? `, connected by ${report.owner}` : ''}. `
      + (report.shared ? 'Shared: it runs commands for the whole organization.' : 'It runs commands for its owner only.'));
  }
  if (report.claimed === false) {
    lines.push(`Unclaimed${report.claim_expires_at ? `: it stops on ${report.claim_expires_at.slice(0, 16).replace('T', ' ')} UTC` : ''}. `
      + 'Keep it: aurora claim prints the link.');
  }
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

export async function main(args, { env = process.env, out = process.stdout, deps = {} } = {}) {
  const { words, options } = parse(args);
  const [command, sub] = words;
  if (options.version || command === 'version') { print(out, CLI_VERSION); return 0; }
  if (!command || options.help || command === 'help') { print(out, HELP); return 0; }

  if (command === 'setup') {
    const result = await setup(options, { env });
    result.running = await (deps.connect || connect)(env);
    print(out, options.json ? result : render(result));
    return 0;
  }
  if (command === 'status') return status(options, { env, out, deps });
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
  if (command === 'watch') return watch({ env, out, follow: options.follow });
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
    print(out, options.json ? finding : fullFinding(finding));
    return 0;
  }
  if (command === 'ask' || command === 'api') {
    try {
      const unknown = Object.keys(options).find((name) => !['d', 'mode', 'session', 'json'].includes(name));
      if (unknown) throw new Error(`Unknown option: ${unknown}`);
      const run = command === 'ask' ? ask : api;
      const { ok, data, answer, session } = await run(words.slice(1), options, { env, deps });
      print(out, command === 'api' ? data : options.json ? { answer, session } : `${answer}\n\nTo go on: aurora ask --session ${session} "..."`);
      return ok ? 0 : 1;
    } catch (error) {
      print(out, options.json ? { error: error.message } : error.message);
      return 1;
    }
  }
  if (command === 'claim') return claim(options, { env, out, deps });
  if (command === 'uninstall') {
    const result = await uninstall({ env });
    print(out, options.json ? result : renderUninstall(result));
    return 0;
  }
  print(out, HELP);
  return 2;
}
