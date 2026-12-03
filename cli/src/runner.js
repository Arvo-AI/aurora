// The loop that makes this laptop Aurora's hands: ask for commands, run the
// ones that pass the laptop's own rules, send the output back.

import path from 'node:path';
import { call as callApi } from './apicall.js';
import { PROGRAM as API, parse as parseApi } from './apirules.js';
import { record } from './audit.js';
import { paths } from './config.js';
import { launcherScript, run as runProgram, which as findProgram } from './exec.js';
import { check } from './readonly.js';
import { apply as applyScope } from './scope.js';

export const sleep = (ms, signal) => new Promise((resolve) => {
  if (signal?.aborted) { resolve(); return; }
  const wake = () => { clearTimeout(timer); signal?.removeEventListener('abort', wake); resolve(); };
  const timer = setTimeout(wake, ms);
  signal?.addEventListener('abort', wake, { once: true });
});

const refusal = (id, reason) => ({ id, exit_code: null, stdout: '', stderr: '', refused: reason });

// Decide and run one command. Never throws and never asks anyone anything.
export async function handle(command, { config, env = process.env, deps = {} }) {
  const which = deps.which || findProgram;
  const run = deps.run || runProgram;
  const audit = deps.audit || record;
  const id = typeof command?.id === 'string' ? command.id : '';
  const argv = command?.argv;

  const decision = check(argv);
  if (!decision.allowed) {
    await audit({ id, argv, decision: 'refused', reason: decision.reason }, env);
    return refusal(id, decision.reason);
  }
  const scoped = applyScope(argv, config.scope, env);
  if (!scoped.allowed) {
    await audit({ id, argv, decision: 'refused', reason: scoped.reason }, env);
    return refusal(id, scoped.reason);
  }
  const timeoutMs = Math.max(1, Math.min(Number(command.timeout_s) || 60, 120)) * 1000;
  if (argv[0] === API) {
    // Not a program: this laptop makes the one listed request itself, with the
    // login it finds here. The audit line has the request and never the login.
    const result = await (deps.callApi || callApi)(parseApi(argv.slice(1)), { env, home: deps.home, timeoutMs, deps });
    if (result.refused) {
      await audit({ id, argv, decision: 'refused', reason: result.refused }, env);
      return refusal(id, result.refused);
    }
    await audit({
      id,
      argv,
      decision: 'ran',
      exit_code: result.exit_code,
      timed_out: result.timed_out,
      bytes: result.stdout.length + result.stderr.length,
      duration_ms: result.duration_ms,
    }, env);
    return { id, ...result };
  }
  const file = await which(argv[0], env);
  if (!file) {
    const script = await (deps.launcherScript || launcherScript)(argv[0], env);
    const reason = script
      ? `${argv[0]} starts through a script on Windows (${path.basename(script)}). Aurora never runs a command through a shell, so it does not run ${argv[0]} on this laptop`
      : `${argv[0]} is not installed on this laptop`;
    await audit({ id, argv, decision: 'refused', reason }, env);
    return refusal(id, reason);
  }
  const result = await run(file, scoped.argv.slice(1), { env: scoped.env, cwd: paths(env).work, timeoutMs });
  await audit({
    id,
    argv: scoped.argv,
    decision: 'ran',
    exit_code: result.exit_code,
    timed_out: result.timed_out,
    bytes: result.stdout.length + result.stderr.length,
    duration_ms: result.duration_ms,
  }, env);
  return { id, ...result };
}

// Poll until told to stop. Resolves with why it stopped.
export async function loop({ api, config, signal, env = process.env, deps = {}, onPoll }) {
  let results = [];
  let failures = 0;
  while (!signal?.aborted) {
    let answer;
    try {
      answer = await api.poll(results);
      results = [];
      failures = 0;
      onPoll?.();
    } catch (error) {
      // The token is gone or the workspace expired: polling again cannot help.
      if (error.status === 401 || error.status === 410 || error.status === 404) {
        return { stopped: error.code || String(error.status), message: error.message };
      }
      failures += 1;
      // Results are kept and sent with the next successful poll.
      await sleep(Math.min(60000, 2000 * 2 ** Math.min(failures, 5)), signal);
      continue;
    }
    const commands = Array.isArray(answer.commands) ? answer.commands : [];
    if (commands.length) {
      results = await Promise.all(commands.map((command) => handle(command, { config, env, deps })));
      continue;
    }
    await sleep(Math.max(250, Math.min(Number(answer.poll_ms) || 2500, 30000)), signal);
  }
  return { stopped: 'aborted' };
}
