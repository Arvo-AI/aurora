import test from 'node:test';
import assert from 'node:assert/strict';
import { main } from '../src/cli.js';
import { tools } from '../src/mcp.js';

const env = { AURORA_API_KEY: 'aurora_mcp_placeholder', AURORA_API_URL: 'https://api.aurora.test/' };

async function run(args, answers, more = {}) {
  const sent = [];
  let printed = '';
  const fetch = async (url, { method, headers, body }) => {
    sent.push({ url, method, key: headers.Authorization, body: body && JSON.parse(body) });
    const [status, data] = answers.shift();
    return { ok: status < 400, status, text: async () => JSON.stringify(data) };
  };
  const code = await main(args, { env: { ...env, ...more }, out: { write: (t) => { printed += t; } }, deps: { fetch, sleep: async () => {} } });
  return { code, sent, printed };
}

test('aurora api sends any route with the person\'s own key', async () => {
  const { code, sent } = await run(['api', 'patch', '/api/incidents/7', '-d', '{"status":"resolved"}'], [[200, { ok: true }]]);
  assert.equal(code, 0);
  assert.deepEqual(sent, [{ url: 'https://api.aurora.test/v1/api/incidents/7', method: 'PATCH',
    key: 'Bearer aurora_mcp_placeholder', body: { status: 'resolved' } }]);
});

test('a refusal is printed and is a failure', async () => {
  const { code, printed } = await run(['api', 'DELETE', '/api/actions/1'], [[403, { error: 'A read-only token cannot make changes.' }]]);
  assert.equal(code, 1);
  assert.match(printed, /read-only/);
});

test('aurora ask waits for the answer and says how to go on', async () => {
  const { code, sent, printed } = await run(['ask', 'why is checkout slow?'], [
    [201, { id: 's1' }], [202, { seq: 0 }], [503, { error: 'busy' }], [200, { status: 'in_progress', messages: [] }],
    [200, { status: 'completed', messages: [{ sender: 'bot', text: 'A bad deploy.' }] }],
  ]);
  assert.equal(code, 0);
  assert.equal(sent[1].body.mode, 'ask');
  assert.match(sent[4].url, /after=1$/);
  assert.match(printed, /A bad deploy\.[^]*--session s1/);
});

test('an answer that cannot be fetched still says which chat it is in', async () => {
  const { code, printed } = await run(['ask', 'hi'], [[201, { id: 's1' }], [202, { seq: 0 }],
    ...Array.from({ length: 10 }, () => [429, { error: 'Too many calls today.' }])]);
  assert.equal(code, 1);
  assert.match(printed, /Too many calls today\.[^]*--session s1/);
});

test('an option it does not know stops it before anything is sent', async () => {
  const { code, sent, printed } = await run(['api', 'POST', '/api/actions', '--data', '{}'], []);
  assert.deepEqual([code, sent.length], [1, 0]);
  assert.match(printed, /Unknown option: data/);
});

test('with no key of the person\'s own, nothing is sent', async () => {
  const { code, sent, printed } = await run(['ask', 'hi'], [], { AURORA_API_KEY: '' });
  assert.deepEqual([code, sent.length], [1, 0]);
  assert.match(printed, /AURORA_API_KEY/);
});

test('the MCP server a coding agent starts still offers no way to change anything', () => {
  assert.deepEqual(tools(0).map((t) => t.name), ['aurora_inbox', 'aurora_status', 'aurora_finding', 'aurora_log']);
});
