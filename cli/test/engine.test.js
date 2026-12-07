import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { mkdir, mkdtemp, readFile, rm, utimes, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { paths } from '../src/config.js';
import { answered, runEngine } from '../src/engine.js';
import { lead } from '../src/lead.js';
import { watch } from '../src/watch.js';

const config = { scope: {}, token: 'placeholder' };
// Fast enough for a test, in the same proportions as the real pace.
const PACE = { beatMs: 20, staleMs: 400, standByMs: 20, configMs: 20 };

async function withHome(work) {
  const root = await mkdtemp(path.join(os.tmpdir(), 'aurora-test-'));
  const env = { AURORA_HOME: path.join(root, 'aurora'), AURORA_TOKEN_STORE: 'file', PATH: '' };
  await mkdir(env.AURORA_HOME, { recursive: true });
  try {
    return await work(env);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
}

const until = async (condition, what) => {
  for (let i = 0; i < 300; i += 1) {
    if (await condition()) return;
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
  assert.fail(`never happened: ${what}`);
};

// One session's engine, with a stand-in for Aurora that counts what it is asked.
function session(env, { answer, made } = {}) {
  const controller = new AbortController();
  const seen = { polls: 0, fetchedWith: [] };
  const api = {
    poll: async () => {
      seen.polls += 1;
      if (answer) return answer(seen.polls);
      return { commands: [], poll_ms: 250 };
    },
    putInventory: async () => ({}),
  };
  const done = runEngine({
    config: made ? { ...config, created_at: made } : config,
    env,
    signal: controller.signal,
    collectFindings: async (args) => { seen.fetchedWith.push(args.api); return []; },
    onFindings: () => {},
    deps: { api, lead: PACE },
  });
  return { seen, done, stop: () => controller.abort() };
}

test('with two sessions open, one engine talks to Aurora and the other takes over when it stops', async () => {
  await withHome(async (env) => {
    const first = session(env);
    await until(() => first.seen.polls > 0, 'the first session polls');
    const second = session(env);
    await new Promise((resolve) => setTimeout(resolve, 150));
    assert.equal(second.seen.polls, 0, 'the second session stands by');

    first.stop();
    assert.deepEqual(await first.done, { stopped: 'aborted' });
    await until(() => second.seen.polls > 0, 'the second session takes over');
    second.stop();
    assert.deepEqual(await second.done, { stopped: 'aborted' });
    await assert.rejects(readFile(paths(env).engine), { code: 'ENOENT' }, 'the lock is given back');
  });
});

test('an engine whose process is gone, or that went quiet, is replaced', async () => {
  await withHome(async (env) => {
    // A process id that cannot be running.
    await writeFile(paths(env).engine, JSON.stringify({ pid: 2 ** 30, id: 'gone' }));
    const lease = await lead(env, PACE);
    assert.ok(lease, 'a dead holder does not keep the lock');
    assert.equal(await lead(env, PACE), null, 'a live holder does');

    // Alive by its process id, but silent for longer than the limit.
    const long = new Date(Date.now() - 60 * 1000);
    await utimes(paths(env).engine, long, long);
    const next = await lead(env, PACE);
    assert.ok(next, 'a holder that stopped saying so is replaced');
    assert.equal(await lease.renew(), false, 'and the old holder finds out');
    await lease.release();
    assert.equal(await next.renew(), true, 'giving up a lock that was lost does not remove the new one');
    await next.release();
  });
});

test('an engine that loses the lock stops polling and stands by', async () => {
  await withHome(async (env) => {
    const first = session(env);
    await until(() => first.seen.polls > 0, 'the first session polls');
    // Another engine takes the lock from under it.
    await writeFile(paths(env).engine, JSON.stringify({ pid: process.pid, id: 'someone-else' }));
    const keep = setInterval(() => { const t = new Date(); utimes(paths(env).engine, t, t).catch(() => {}); }, 20);
    await new Promise((resolve) => setTimeout(resolve, 120));
    const before = first.seen.polls;
    await new Promise((resolve) => setTimeout(resolve, 400));
    clearInterval(keep);
    assert.ok(first.seen.polls - before <= 1, `it kept polling: ${first.seen.polls - before}`);
    first.stop();
    await first.done;
    assert.equal(JSON.parse(await readFile(paths(env).engine, 'utf8')).id, 'someone-else');
  });
});

test('what Aurora says ends every session in turn: the one standing by hears it next', async () => {
  await withHome(async (env) => {
    const gone = () => { throw Object.assign(new Error('workspace expired'), { status: 410, code: 'CLAIM_EXPIRED' }); };
    const first = session(env, { answer: gone });
    const second = session(env, { answer: gone });
    assert.equal((await first.done).stopped, 'CLAIM_EXPIRED');
    assert.equal((await second.done).stopped, 'CLAIM_EXPIRED');
  });
});

test('a session that stands by shows only what is already on the laptop', async () => {
  await withHome(async (env) => {
    const held = await lead(env, PACE);
    const keep = setInterval(() => { held.renew(); }, 20);
    // The first findings check comes four seconds in, so call the engine's
    // collector the way it would be called, through a short run.
    const standing = session(env);
    await new Promise((resolve) => setTimeout(resolve, 200));
    assert.equal(standing.seen.polls, 0);
    standing.stop();
    await standing.done;
    clearInterval(keep);
    await held.release();
    assert.ok(standing.seen.fetchedWith.every((api) => api === null));
  });
});

test('after an uninstall there is nothing to lead, and the folder is not brought back', async () => {
  await withHome(async (env) => {
    await rm(env.AURORA_HOME, { recursive: true, force: true });
    assert.equal(await lead(env, PACE), null);
    await assert.rejects(readFile(paths(env).engine), { code: 'ENOENT' });
  });
});

const onDisk = (env, made) => writeFile(paths(env).config, JSON.stringify({ version: 1, created_at: made, scope: {} }));

test('an engine stops when setup has made a new config, and no longer counts as connected', async () => {
  await withHome(async (env) => {
    await onDisk(env, 'first');
    const old = session(env, { made: 'first' });
    await until(() => answered(env), 'the laptop counts as connected');
    // Setup with another token: the config is made anew.
    await onDisk(env, 'second');
    assert.deepEqual(await old.done, { stopped: 'aborted' });
    assert.equal(await answered(env), false, 'what the old engine was told says nothing about the new config');
    const next = session(env, { made: 'second' });
    await until(() => answered(env), 'the engine for the new config takes over');
    next.stop();
    await next.done;
  });
});

test('a scope that setup narrowed reaches the engine that is already running, which keeps running', async () => {
  await withHome(async (env) => {
    await onDisk(env, 'first');
    const controller = new AbortController();
    const mine = { ...config, created_at: 'first' };
    const done = runEngine({
      config: mine, env, signal: controller.signal, collectFindings: async () => [], onFindings: () => {},
      deps: { api: { poll: async () => ({ commands: [], poll_ms: 20 }), putInventory: async () => ({}) }, lead: PACE },
    });
    await until(() => answered(env), 'the laptop counts as connected');
    // Setup again with the same token: the same config, with a tool left out.
    await writeFile(paths(env).config, JSON.stringify({ version: 1, created_at: 'first', scope: { without: ['datadog'] } }));
    await until(() => mine.scope.without?.includes('datadog'), 'commands are checked against the new scope');
    assert.equal(await answered(env), true, 'the same engine is still the one connected');
    controller.abort();
    assert.deepEqual(await done, { stopped: 'aborted' });
  });
});

test('the engine setup starts follows the nearest process still there, and stops when it is gone', async () => {
  await withHome(async (env) => {
    await writeFile(paths(env).config, JSON.stringify({ version: 1, token: 'placeholder', scope: {} }));
    const stayer = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
    let polls = 0;
    const api = { poll: async () => { polls += 1; return { commands: [], poll_ms: 20 }; }, putInventory: async () => ({}) };
    const deps = { api, lead: PACE, settleMs: 40, everyMs: 20 };
    // The shell that ran setup: gone by the time the engine looks.
    const gone = spawnSync(process.execPath, ['-e', '']).pid;
    const done = watch({ env, out: { write() {} }, deps, follow: `${gone},${stayer.pid}` });
    try {
      await until(() => polls > 0, 'it talks to Aurora');
      const before = polls;
      await until(() => polls > before + 1, 'it is still running after it has picked what to follow');
    } finally {
      stayer.kill();
    }
    assert.equal(await done, 0);
    // Nothing above setup is left: it does not stay.
    assert.equal(await watch({ env, out: { write() {} }, deps, follow: String(gone) }), 0);
  });
});
