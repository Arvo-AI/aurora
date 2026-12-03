import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { handle, loop } from '../src/runner.js';

const config = { scope: { aws: { profiles: ['work'] }, kubectl: { contexts: ['prod'] }, gh: { hosts: ['github.com'], owners: ['Acme'] } } };

function fakes() {
  const ran = [];
  const logged = [];
  return {
    ran,
    logged,
    deps: {
      which: async (program) => `/usr/local/bin/${program}`,
      run: async (file, args, options) => {
        ran.push({ file, args, options });
        return { exit_code: 0, stdout: 'ok', stderr: '', timed_out: false, truncated: false, duration_ms: 3 };
      },
      audit: async (entry) => { logged.push(entry); },
    },
  };
}

test('a read is run with no shell, with the login pinned, and logged', async () => {
  const f = fakes();
  const result = await handle({ id: 'a1', argv: ['aws', 'ecs', 'list-clusters'], timeout_s: 30 }, { config, env: { PATH: '/bin' }, deps: f.deps });
  assert.equal(result.exit_code, 0);
  assert.equal(result.stdout, 'ok');
  assert.equal(f.ran.length, 1);
  assert.equal(f.ran[0].file, '/usr/local/bin/aws');
  // The profile is in the command itself: exported keys would win over AWS_PROFILE alone.
  assert.deepEqual(f.ran[0].args, ['--profile', 'work', 'ecs', 'list-clusters']);
  assert.equal(f.ran[0].options.env.AWS_PROFILE, 'work');
  assert.equal(f.ran[0].options.timeoutMs, 30000);
  assert.equal(f.logged[0].decision, 'ran');
});

test('a write is refused, never started, and logged with the reason', async () => {
  const f = fakes();
  const result = await handle({ id: 'a2', argv: ['kubectl', 'delete', 'pod', 'x'] }, { config, env: {}, deps: f.deps });
  assert.match(result.refused, /not a read/);
  assert.equal(result.exit_code, null);
  assert.equal(f.ran.length, 0);
  assert.equal(f.logged[0].decision, 'refused');
});

test('a read outside the scope is refused and never started', async () => {
  const f = fakes();
  const result = await handle({ id: 'a3', argv: ['aws', 'ecs', 'list-clusters', '--profile', 'personal'] }, { config, env: {}, deps: f.deps });
  assert.match(result.refused, /not in scope/);
  assert.equal(f.ran.length, 0);
});

test('a malformed command from the server is refused, not thrown', async () => {
  const f = fakes();
  for (const command of [{}, { id: 'x' }, { id: 'x', argv: 'aws s3 ls' }, null, { id: 'x', argv: [] }]) {
    const result = await handle(command, { config, env: {}, deps: f.deps });
    assert.ok(result.refused);
  }
  assert.equal(f.ran.length, 0);
});

test('a program that is not installed is refused', async () => {
  const f = fakes();
  f.deps.which = async () => null;
  const result = await handle({ id: 'a4', argv: ['gh', 'pr', 'list', '--repo', 'Acme/api'] }, { config, env: {}, deps: f.deps });
  assert.match(result.refused, /not installed/);
});

test('the timeout is capped whatever the server asks for', async () => {
  const f = fakes();
  await handle({ id: 'a5', argv: ['aws', 'ecs', 'list-clusters'], timeout_s: 99999 }, { config, env: {}, deps: f.deps });
  assert.equal(f.ran[0].options.timeoutMs, 120000);
});

test('the loop sends results with the next poll and stops when the token is gone', async () => {
  const f = fakes();
  const seen = [];
  const answers = [
    { commands: [{ id: 'c1', argv: ['aws', 'ecs', 'list-clusters'], timeout_s: 5 }, { id: 'c2', argv: ['aws', 'ec2', 'terminate-instances'], timeout_s: 5 }], poll_ms: 1 },
    { commands: [], poll_ms: 250 },
  ];
  const api = {
    poll: async (results) => {
      seen.push(results);
      if (!answers.length) { const error = new Error('gone'); error.status = 401; error.code = 'UNAUTHORIZED'; throw error; }
      return answers.shift();
    },
  };
  const ended = await loop({ api, config, env: {}, deps: f.deps });
  assert.equal(ended.stopped, 'UNAUTHORIZED');
  assert.deepEqual(seen[0], []);
  assert.equal(seen[1].length, 2);
  assert.equal(seen[1][0].id, 'c1');
  assert.equal(seen[1][0].exit_code, 0);
  assert.match(seen[1][1].refused, /not a read/);
});

test('the real audit log records a refusal on disk', async () => {
  const home = await mkdtemp(path.join(os.tmpdir(), 'aurora-test-'));
  try {
    const env = { AURORA_HOME: home };
    await handle({ id: 'z1', argv: ['kubectl', 'delete', 'ns', 'prod'] }, { config, env, deps: { which: async () => null } });
    const lines = (await readFile(path.join(home, 'audit.log'), 'utf8')).trim().split('\n');
    const entry = JSON.parse(lines[0]);
    assert.equal(entry.decision, 'refused');
    assert.deepEqual(entry.argv, ['kubectl', 'delete', 'ns', 'prod']);
  } finally {
    await rm(home, { recursive: true, force: true });
  }
});
