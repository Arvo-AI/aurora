import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { SERVER_NAME, createServer, tools } from '../src/mcp.js';
import { hold } from '../src/findings.js';
import { writeConfig } from '../src/config.js';

const ENTRY = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'bin', 'aurora.js');

const finding = {
  id: 'd59f2deb-8d93-4fe5-bca0-33044fdb077d', title: 'checkout failing', service: 'checkout', severity: 'medium',
  summary: 'The root cause was a rollout to an image tag that does not exist.\n\n## Next steps\n\n- Roll it back.',
  url: 'http://app/incidents/d59f2deb',
};

async function withHome(work) {
  const home = await mkdtemp(path.join(os.tmpdir(), 'aurora-mcp-'));
  try {
    return await work({ AURORA_HOME: home, AURORA_NO_NOTIFY: '1' }, home);
  } finally {
    await rm(home, { recursive: true, force: true });
  }
}

function harness(env, deps = {}) {
  const sent = [];
  const server = createServer({
    env,
    send: (message) => sent.push(message),
    command: async (words) => `ran: ${words.join(' ')}`,
    deps,
  });
  const ask = async (method, params, id = sent.length + 1) => {
    await server.handle({ jsonrpc: '2.0', id, method, params });
    return sent.find((m) => m.id === id);
  };
  return { server, sent, ask };
}

test('the handshake names the server, offers tools, and tells the agent what Aurora is', async () => {
  await withHome(async (env) => {
    const { ask, server, sent } = harness(env);
    const hello = await ask('initialize', { protocolVersion: '2025-06-18', capabilities: {}, clientInfo: { name: 't' } });
    assert.equal(hello.result.protocolVersion, '2025-06-18');
    assert.equal(hello.result.serverInfo.name, SERVER_NAME);
    assert.deepEqual(hello.result.capabilities, { tools: { listChanged: true } });
    assert.match(hello.result.instructions, /aurora_inbox/);
    await server.handle({ jsonrpc: '2.0', method: 'notifications/initialized' });
    assert.equal(server.ready, true);
    assert.equal(sent.length, 1, 'a notification gets no reply');
  });
});

test('a protocol revision this server does not know is answered with one it does', async () => {
  await withHome(async (env) => {
    const hello = await harness(env).ask('initialize', { protocolVersion: '2099-01-01' });
    assert.equal(hello.result.protocolVersion, '2025-06-18');
  });
});

test('the four tools are listed, and the inbox says so when something is waiting', async () => {
  assert.deepEqual(tools(0).map((t) => t.name), ['aurora_inbox', 'aurora_status', 'aurora_finding', 'aurora_log']);
  assert.match(tools(2)[0].description, /^2 NEW\. Aurora finished 2 root-cause analyses/);
  assert.match(tools(1)[0].description, /^1 NEW\. Aurora finished a root-cause analysis/);
  for (const tool of tools(0)) assert.equal(tool.inputSchema.type, 'object');
});

test('with no setup the inbox says how to set up, and nothing is fetched', async () => {
  await withHome(async (env) => {
    const answer = await harness(env).ask('tools/call', { name: 'aurora_inbox', arguments: {} });
    assert.match(answer.result.content[0].text, /not set up/);
    assert.equal(answer.result.isError, false);
  });
});

test('a held finding is given to the agent once, with the cause and what to do', async () => {
  await withHome(async (env) => {
    await writeConfig({ token: 'aul_x', url: 'http://aurora.test' }, env);
    let pending = [finding];
    const api = { findings: async () => ({ findings: pending }), ackFindings: async () => { pending = []; } };
    // The engine found it while nobody could be told.
    assert.equal((await hold({ api, env })).length, 1);

    const { ask, server, sent } = harness(env, { api });
    await server.handle({ jsonrpc: '2.0', method: 'notifications/initialized' });
    const listed = await ask('tools/list', {}, 'list-1');
    assert.match(listed.result.tools[0].description, /^1 NEW/);

    const first = await ask('tools/call', { name: 'aurora_inbox', arguments: {} }, 'call-1');
    const told = first.result.content[0].text;
    assert.match(told, /finished 1 investigation that the user has not been told about/);
    assert.match(told, /root cause was a rollout/);
    assert.match(told, /aurora finding d59f2deb/);
    assert.ok(sent.some((m) => m.method === 'notifications/tools/list_changed'), 'the stale count is withdrawn');

    const second = await ask('tools/call', { name: 'aurora_inbox', arguments: {} }, 'call-2');
    assert.equal(second.result.content[0].text, 'Nothing new from Aurora.');
    const relisted = await ask('tools/list', {}, 'list-2');
    assert.doesNotMatch(relisted.result.tools[0].description, /NEW/);
  });
});

test('status, finding and log answer with what the command prints', async () => {
  await withHome(async (env) => {
    const { ask } = harness(env);
    assert.equal((await ask('tools/call', { name: 'aurora_status' }, 1)).result.content[0].text, 'ran: status');
    assert.equal((await ask('tools/call', { name: 'aurora_finding', arguments: { id: 'abc' } }, 2)).result.content[0].text, 'ran: finding abc');
    assert.equal((await ask('tools/call', { name: 'aurora_log', arguments: { limit: 5000 } }, 3)).result.content[0].text, 'ran: log -n 200');
    const missing = await ask('tools/call', { name: 'aurora_finding', arguments: {} }, 4);
    assert.equal(missing.result.isError, true);
  });
});

test('unknown tools and methods are refused without taking the server down', async () => {
  await withHome(async (env) => {
    const { ask, server, sent } = harness(env);
    assert.equal((await ask('tools/call', { name: 'aurora_delete_everything' }, 1)).error.code, -32602);
    assert.equal((await ask('no/such/method', {}, 2)).error.code, -32601);
    assert.deepEqual((await ask('resources/list', {}, 3)).result, { resources: [] });
    assert.deepEqual((await ask('ping', {}, 4)).result, {});
    const before = sent.length;
    await server.handle({ jsonrpc: '2.0', method: 'notifications/cancelled', params: {} });
    await server.handle({ jsonrpc: '2.0', id: 9, result: {} });
    assert.equal(sent.length, before, 'notifications and stray answers get no reply');
  });
});

test('a tool that throws answers with an error result, not a crash', async () => {
  await withHome(async (env) => {
    const sent = [];
    const server = createServer({ env, send: (m) => sent.push(m), command: async () => { throw new Error('boom'); } });
    await server.handle({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'aurora_status' } });
    assert.equal(sent[0].result.isError, true);
    assert.match(sent[0].result.content[0].text, /boom/);
  });
});

// The real process, as a harness would start it: every line it writes must be
// a protocol message, and it must leave when the harness closes the pipe.
test('the real server speaks only JSON-RPC on stdout and exits when stdin closes', async () => {
  await withHome(async (env, home) => {
    await writeFile(path.join(home, 'audit.log'), '');
    const child = spawn(process.execPath, [ENTRY, 'mcp'], { env: { ...process.env, ...env }, stdio: ['pipe', 'pipe', 'pipe'] });
    let stdout = '';
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    const exited = new Promise((resolve) => child.on('close', resolve));
    const say = (message) => child.stdin.write(`${JSON.stringify(message)}\n`);
    say({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2025-03-26', capabilities: {}, clientInfo: { name: 't', version: '0' } } });
    say({ jsonrpc: '2.0', method: 'notifications/initialized' });
    say({ jsonrpc: '2.0', id: 2, method: 'tools/list' });
    child.stdin.write('this is not json\n');
    say({ jsonrpc: '2.0', id: 3, method: 'tools/call', params: { name: 'aurora_inbox', arguments: {} } });
    const deadline = Date.now() + 8000;
    while (stdout.split('\n').filter(Boolean).length < 4 && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    child.stdin.end();
    const code = await Promise.race([exited, new Promise((resolve) => setTimeout(() => resolve('still running'), 8000))]);
    if (code === 'still running') child.kill('SIGKILL');
    assert.equal(code, 0);

    const messages = stdout.split('\n').filter(Boolean).map((line) => JSON.parse(line));
    assert.equal(messages.length, 4);
    assert.equal(messages[0].result.protocolVersion, '2025-03-26');
    assert.equal(messages[1].result.tools.length, 4);
    assert.equal(messages[2].error.code, -32700);
    assert.match(messages[3].result.content[0].text, /not set up/);
  });
});
