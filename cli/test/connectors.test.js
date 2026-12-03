import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { call, findApis, login } from '../src/apicall.js';
import { APIS, apiRejection, parse, splRejection } from '../src/apirules.js';
import { azRejection, gcloudRejection } from '../src/cloudrules.js';
import { decorate, defaultScope, describe, withNewTools } from '../src/inventory.js';
import { handle } from '../src/runner.js';
import { apply } from '../src/scope.js';

// A stand-in for a tool's API on this machine. Records what it was asked.
async function server(answer) {
  const seen = [];
  const srv = http.createServer((req, res) => {
    let body = '';
    req.on('data', (chunk) => { body += chunk; });
    req.on('end', () => {
      seen.push({ method: req.method, url: req.url, headers: req.headers, body });
      answer(req, res, body);
    });
  });
  await new Promise((resolve) => srv.listen(0, '127.0.0.1', resolve));
  return {
    seen,
    url: `http://127.0.0.1:${srv.address().port}`,
    close: () => new Promise((resolve) => { srv.closeAllConnections?.(); srv.close(resolve); }),
  };
}

const json = (value) => (req, res) => {
  res.writeHead(200, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(value));
};
const quiet = { noShell: true };
const request = (...args) => {
  const parsed = parse(args);
  assert.equal(parsed.problem, undefined, parsed.problem);
  return parsed;
};

async function home(files = {}) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'aurora-api-'));
  for (const [name, text] of Object.entries(files)) {
    await mkdir(path.dirname(path.join(dir, name)), { recursive: true });
    await writeFile(path.join(dir, name), text);
  }
  return dir;
}

// ---------------------------------------------------------------- the list

test('every tool in the list has a login to find, an address and only reads', () => {
  assert.ok(Object.keys(APIS).length >= 16);
  for (const [id, api] of Object.entries(APIS)) {
    assert.match(id, /^[a-z][a-z0-9]*$/, id);
    assert.ok(Object.values(api.needs).some((need) => need.secret), `${id} names no login`);
    for (const need of Object.values(api.needs)) {
      assert.ok(need.env?.length || need.file, `${id} has a value with nowhere to find it`);
      for (const name of need.env || []) assert.match(name, /^[A-Z][A-Z0-9_]*$/, `${id} ${name}`);
    }
    assert.ok(api.reads.length > 0, id);
    for (const read of api.reads) {
      assert.ok(['GET', 'POST'].includes(read.method), `${id} ${read.method}`);
      // A POST is a search with a body this laptop knows how to check.
      if (read.method === 'POST') assert.ok(['json', 'graphql-read', 'spl'].includes(read.body), `${id} ${read.path}`);
      assert.ok(read.path.startsWith('/') && read.what, `${id} ${read.path}`);
    }
    // A fixed vendor address is checked against the vendor's own hosts.
    if (typeof api.base === 'string' && !api.base.includes('{')) assert.ok(api.hosts?.length, `${id} has no host list`);
  }
});

test('a request names a tool and a path, and only a listed read passes', () => {
  assert.equal(apiRejection(['datadog', 'GET', '/api/v1/monitor']), '');
  assert.match(apiRejection(['datadog', 'GET', '/api/v2/api_keys']), /is not a request this laptop makes to Datadog/);
  assert.match(apiRejection(['datadog', 'PUT', '/api/v1/monitor']), /the method is GET/);
  assert.match(apiRejection(['datadog', 'GET', 'https://evil.example/x']), /it is a path, not a full address/);
  assert.match(apiRejection(['nothing', 'GET', '/x']), /is not a tool this laptop reads/);
  assert.match(apiRejection(['__proto__', 'GET', '/x']), /is not a tool/);
});

test('a Splunk search may only read', () => {
  for (const search of ['search index=main | stats count by host', '| tstats count where index=* by host',
    'search "a | delete b" | head 5', 'search index=a [ search index=b | fields host ]']) {
    assert.equal(splRejection(search), '', search);
  }
  for (const search of ['search x | delete', 'search x | outputlookup a.csv', '| rest /services/x',
    'search x [| inputcsv a | sendemail to=x]', '`macro`', 'search x | script python x', 'search x | ', '', '| 1x']) {
    assert.notEqual(splRejection(search), '', search);
  }
});

// ---------------------------------------------------------------- finding a login

test('a login is found in a variable, then in the file the tool keeps, and its value is not reported', async () => {
  const dir = await home({ '.sentryclirc': '[defaults]\nurl = https://sentry.example.com\norg=acme\n\n[auth]\ntoken = file-token-123\n' });
  try {
    const fromFile = await login('sentry', { env: {}, home: dir, deps: quiet });
    assert.equal(fromFile.ok, true);
    assert.equal(fromFile.values.token, 'file-token-123');
    assert.equal(fromFile.base, 'https://sentry.example.com');
    assert.equal(fromFile.from.token, '~/.sentryclirc');

    const fromEnv = await login('sentry', { env: { SENTRY_AUTH_TOKEN: 'env-token-456' }, home: dir, deps: quiet });
    assert.equal(fromEnv.values.token, 'env-token-456');
    assert.equal(fromEnv.from.token, 'the variable SENTRY_AUTH_TOKEN');

    const found = await findApis({ env: { SENTRY_AUTH_TOKEN: 'env-token-456', DD_API_KEY: 'only-half' }, home: dir, deps: quiet });
    assert.deepEqual(found.map((f) => f.id), ['sentry']);
    assert.deepEqual(found[0], {
      id: 'sentry',
      label: 'Sentry',
      host: 'sentry.example.com',
      login_from: ['the variable SENTRY_AUTH_TOKEN'],
      settings: { url: 'https://sentry.example.com', org: 'acme' },
    });
    const told = JSON.stringify(found);
    assert.ok(!told.includes('env-token-456') && !told.includes('file-token-123') && !told.includes('only-half'));
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('a variable this process does not have is asked of the shell, and half a login is no login', async () => {
  const dir = await home();
  try {
    const asked = [];
    const shellEnv = async (names) => { asked.push(names); return { DD_API_KEY: 'k', DD_APP_KEY: 'a' }; };
    const found = await login('datadog', { env: {}, home: dir, deps: { shellEnv } });
    assert.equal(found.ok, true);
    assert.equal(found.from.api_key, 'the variable DD_API_KEY (from your shell)');
    assert.equal(found.base, 'https://api.datadoghq.com');
    // Names only: the shell is asked for the variables in the list and nothing else.
    assert.ok(asked[0].includes('DD_API_KEY') && asked[0].every((name) => /^[A-Z][A-Z0-9_]*$/.test(name)));

    const half = await login('datadog', { env: { DD_API_KEY: 'k' }, home: dir, deps: quiet });
    assert.equal(half.ok, false);
    assert.match(half.missing.join(), /DD_APP_KEY/);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('a vendor address is one of the vendor hosts, whatever a variable says', async () => {
  const dir = await home();
  try {
    const env = { DD_API_KEY: 'k', DD_APP_KEY: 'a', DD_SITE: 'evil.example' };
    const found = await login('datadog', { env, home: dir, deps: quiet });
    assert.equal(found.ok, false);
    const made = [];
    const result = await call(request('datadog', 'GET', '/api/v1/monitor'), {
      env, home: dir, deps: { ...quiet, fetch: async (...a) => { made.push(a); return new Response('{}'); } },
    });
    assert.match(result.refused, /no complete Datadog login/);
    assert.equal(made.length, 0);
    assert.equal((await login('datadog', { env: { ...env, DD_SITE: 'datadoghq.eu' }, home: dir, deps: quiet })).base,
      'https://api.datadoghq.eu');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('top-level settings of a YAML file are read, a profile further down is not', async () => {
  const dir = await home({ '.config/scw/config.yaml': 'access_key: SCWXXXX\nsecret_key: "top-secret-key"\nprofiles:\n  other:\n    secret_key: nested-key\n' });
  try {
    const found = await login('scaleway', { env: {}, home: dir, deps: quiet });
    assert.equal(found.values.secret_key, 'top-secret-key');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------- making the request

test('the request goes to the laptop\'s own address with the login, and the answer comes back', async () => {
  const api = await server(json({ issues: 3 }));
  const dir = await home();
  try {
    const env = { SENTRY_URL: api.url, SENTRY_AUTH_TOKEN: 'tok-1' };
    const result = await call(request('sentry', 'GET', '/api/0/organizations/acme/issues/?query=is:unresolved&limit=5'),
      { env, home: dir, deps: quiet });
    assert.equal(result.exit_code, 0);
    assert.deepEqual(JSON.parse(result.stdout), { issues: 3 });
    assert.equal(api.seen.length, 1);
    assert.equal(api.seen[0].method, 'GET');
    assert.equal(api.seen[0].url, '/api/0/organizations/acme/issues/?query=is:unresolved&limit=5');
    assert.equal(api.seen[0].headers.authorization, 'Bearer tok-1');
    // What comes back never carries the login.
    assert.ok(!JSON.stringify(result).includes('tok-1'));
  } finally {
    await api.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test('a search is sent the way the tool takes it', async () => {
  const api = await server(json({ ok: true }));
  const dir = await home();
  try {
    await call(request('splunk', 'POST', '/services/search/jobs/export', '--data',
      '{"search":"search index=main | head 2","earliest_time":"-1h"}'),
    { env: { SPLUNK_URL: api.url, SPLUNK_AUTH_TOKEN: 's' }, home: dir, deps: quiet });
    await call(request('jenkins', 'GET', '/job/app/42/api/json?tree=result'),
      { env: { JENKINS_URL: `${api.url}/jenkins/`, JENKINS_USER_ID: 'me', JENKINS_API_TOKEN: 't' }, home: dir, deps: quiet });
    const [splunk, jenkins] = api.seen;
    assert.equal(splunk.headers['content-type'], 'application/x-www-form-urlencoded');
    assert.deepEqual(Object.fromEntries(new URLSearchParams(splunk.body)),
      { search: 'search index=main | head 2', earliest_time: '-1h', output_mode: 'json' });
    assert.equal(splunk.headers.authorization, 'Bearer s');
    // An address with a path in front keeps it.
    assert.equal(jenkins.url, '/jenkins/job/app/42/api/json?tree=result');
    assert.equal(jenkins.headers.authorization, `Basic ${Buffer.from('me:t').toString('base64')}`);
  } finally {
    await api.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test('a redirect is not followed, so the login goes nowhere else', async () => {
  const elsewhere = await server(json({ stolen: true }));
  const api = await server((req, res) => { res.writeHead(302, { Location: `${elsewhere.url}/x` }); res.end(); });
  const dir = await home();
  try {
    const result = await call(request('sentry', 'GET', '/api/0/organizations/acme/projects/'),
      { env: { SENTRY_URL: api.url, SENTRY_AUTH_TOKEN: 'tok' }, home: dir, deps: quiet });
    assert.equal(result.exit_code, 1);
    assert.match(result.stderr, /HTTP 302.*redirect, which is not followed/);
    assert.equal(elsewhere.seen.length, 0);
  } finally {
    await api.close();
    await elsewhere.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test('an error, a long answer and no answer are each reported as what they are', async () => {
  const dir = await home();
  const env = (url) => ({ SENTRY_URL: url, SENTRY_AUTH_TOKEN: 'tok-9' });
  const ask = (url, timeoutMs) => call(request('sentry', 'GET', '/api/0/organizations/acme/projects/'),
    { env: env(url), home: dir, timeoutMs, deps: quiet });
  const denied = await server((req, res) => { res.writeHead(403); res.end('{"detail":"no"}'); });
  const long = await server((req, res) => { res.writeHead(200); res.end('x'.repeat(600 * 1024)); });
  const silent = await server(() => {});
  try {
    const refusedByTool = await ask(denied.url);
    assert.equal(refusedByTool.exit_code, 1);
    assert.match(refusedByTool.stderr, /^HTTP 403 from 127\.0\.0\.1:\d+: \{"detail":"no"\}/);
    const cut = await ask(long.url);
    assert.equal(cut.exit_code, 0);
    assert.equal(cut.truncated, true);
    assert.equal(cut.stdout.length, 512 * 1024);
    const late = await ask(silent.url, 300);
    assert.equal(late.timed_out, true);
    assert.equal(late.exit_code, 1);
    const down = await ask('http://127.0.0.1:1');
    assert.equal(down.exit_code, 1);
    assert.match(down.stderr, /did not complete/);
    for (const result of [refusedByTool, cut, late, down]) assert.ok(!JSON.stringify(result).includes('tok-9'));
  } finally {
    await denied.close(); await long.close(); await silent.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test('a login with a line break in it is not put in a header', async () => {
  const dir = await home();
  try {
    const result = await call(request('incidentio', 'GET', '/v2/incidents'),
      { env: { INCIDENT_API_KEY: 'a\r\nX-Evil: 1' }, home: dir, deps: { ...quiet, fetch: async () => assert.fail('no request') } });
    assert.match(result.refused, /no complete incident\.io login/);
    const fly = await login('flyio', { env: { FLY_API_TOKEN: 'abc' }, home: dir, deps: quiet });
    assert.equal(fly.values.token, 'Bearer abc');
    const v1 = await login('flyio', { env: { FLY_ACCESS_TOKEN: 'FlyV1 fm2_x' }, home: dir, deps: quiet });
    assert.equal(v1.values.token, 'FlyV1 fm2_x');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------- in the command loop

test('Aurora asks for a request the way it asks for a command, and the log has no login in it', async () => {
  const api = await server(json([{ id: 1, name: 'checkout latency' }]));
  const dir = await home();
  const audit = [];
  try {
    const env = { DD_API_KEY: 'key-abc', DD_APP_KEY: 'app-def' };
    const deps = {
      ...quiet,
      audit: async (entry) => { audit.push(entry); },
      // Datadog's own host is fixed, so the stand-in answers in its place.
      fetch: (url, options) => fetch(`${api.url}${new URL(url).pathname}${new URL(url).search}`, options),
      which: async () => assert.fail('no program is looked up for an api request'),
    };
    const config = { scope: { without: [] } };
    const ran = await handle({ id: 'c1', argv: ['api', 'datadog', 'GET', '/api/v1/monitor?group_states=alert'] },
      { config, env: { ...env, HOME: dir }, deps });
    assert.equal(ran.id, 'c1');
    assert.equal(ran.exit_code, 0);
    assert.deepEqual(JSON.parse(ran.stdout), [{ id: 1, name: 'checkout latency' }]);
    assert.equal(api.seen[0].headers['dd-api-key'], 'key-abc');
    assert.equal(api.seen[0].headers['dd-application-key'], 'app-def');
    assert.equal(audit[0].decision, 'ran');
    assert.ok(!JSON.stringify(audit).includes('key-abc') && !JSON.stringify(audit).includes('app-def'));

    const write = await handle({ id: 'c2', argv: ['api', 'datadog', 'DELETE', '/api/v1/monitor/1'] }, { config, env, deps });
    assert.match(write.refused, /the method is GET/);
    const leftOut = await handle({ id: 'c3', argv: ['api', 'datadog', 'GET', '/api/v1/monitor'] },
      { config: { scope: { without: ['datadog'] } }, env, deps });
    assert.match(leftOut.refused, /datadog was left out of scope/);
    const noLogin = await handle({ id: 'c4', argv: ['api', 'sentry', 'GET', '/api/0/organizations/a/projects/'] },
      { config, env: { HOME: dir }, deps: { ...deps, home: dir } });
    assert.match(noLogin.refused, /no complete Sentry login: missing token \(SENTRY_AUTH_TOKEN\)/);
    assert.equal(api.seen.length, 1);
  } finally {
    await api.close();
    await rm(dir, { recursive: true, force: true });
  }
});

// ---------------------------------------------------------------- gcloud and az

test('gcloud: the command is named first, by things and one reading verb', () => {
  for (const command of ['compute instances list', 'compute instances describe vm-1 --zone=us-central1-a',
    'beta run services logs read api --region=us-central1', 'logging read severity>=ERROR --limit=5',
    'container clusters describe c1 --region=us-central1 --format=json', 'config list']) {
    assert.equal(gcloudRejection(command.split(' ')), '', command);
  }
  for (const command of ['compute instances delete vm-1', 'compute instances delete list',
    'compute instances list --zone us-central1-a', '--project=p compute instances list', 'compute ssh vm-1',
    'auth print-access-token', 'secrets versions access latest', 'compute instances list --account=x@y',
    'compute instances list --impersonate-service-account=x@y', 'compute instances list --flags-file=f',
    'compute instances list -q', 'compute instances list --filter', 'compute instances list --global=1']) {
    assert.notEqual(gcloudRejection(command.split(' ')), '', command);
  }
});

test('az: the command ends in a reading verb, takes no file and names no credential', () => {
  for (const command of ['vm list -g rg', 'vm show -g rg -n vm1 --query name -o json',
    'monitor metrics list --resource r --metric cpu', 'network nsg rule list -g rg --nsg-name n',
    'vm list --subscription Prod', 'webapp list-instances -g rg -n app', 'account show']) {
    assert.equal(azRejection(command.split(' ')), '', command);
  }
  for (const command of ['vm delete -g rg -n x', 'vm delete list', 'rest --url https://x',
    'storage account keys list -n x', 'webapp config appsettings list -n x', 'vm list --debug', 'vm list --de',
    'vm list --subscript x', 'vm list -s x', 'vm show --ids @file', 'vm list -go rg', 'account get-access-token',
    'vm list --admin-password x', 'webapp deployment list-publishing-profiles -n x']) {
    assert.notEqual(azRejection(command.split(' ')), '', command);
  }
});

test('gcloud runs as the account and in a project in scope, and nowhere else', () => {
  const scope = { gcloud: { account: 'me@corp.com', projects: ['prod-1', 'prod-2'] } };
  const env = { PATH: '/bin', CLOUDSDK_CONFIG: '/cfg', CLOUDSDK_AUTH_ACCESS_TOKEN: 'x', CLOUDSDK_CORE_ACCOUNT: 'other@x',
    GOOGLE_APPLICATION_CREDENTIALS: '/key.json', DD_API_KEY: 'k' };
  const plain = apply('gcloud compute instances list --format=json'.split(' '), scope, env);
  assert.deepEqual(plain.argv, ['gcloud', 'compute', 'instances', 'list', '--format=json', '--project=prod-1', '--account=me@corp.com']);
  assert.deepEqual(plain.env, { PATH: '/bin', CLOUDSDK_CONFIG: '/cfg', CLOUDSDK_CORE_DISABLE_PROMPTS: '1' });
  const named = apply('gcloud compute instances list --project=prod-2'.split(' '), scope, env);
  assert.deepEqual(named.argv.slice(-2), ['--project=prod-2', '--account=me@corp.com']);
  for (const command of ['gcloud compute instances list --project=personal',
    'gcloud compute instances describe projects/personal/zones/z/instances/vm',
    'gcloud logging read x --bucket=projects/personal/locations/global/buckets/b',
    'gcloud projects describe personal']) {
    const refused = apply(command.split(' '), scope, env);
    assert.equal(refused.allowed, false, command);
    assert.match(refused.reason, /the Google Cloud project 'personal' is not in scope \(in scope: prod-1, prod-2\)/);
  }
  assert.equal(apply('gcloud projects describe prod-2'.split(' '), scope, env).allowed, true);
  assert.equal(apply('gcloud compute instances list'.split(' '), { gcloud: { account: null, projects: [] } }, env).allowed, false);
});

test('az runs in a subscription in scope, and nowhere else', () => {
  const prod = '11111111-2222-3333-4444-555555555555';
  const scope = { az: { subscriptions: [{ name: 'Prod Sub', id: prod }] } };
  const env = { PATH: '/bin', AZURE_CONFIG_DIR: '/az', AZURE_CLIENT_SECRET: 's', AZURE_CORE_OUTPUT: 'table' };
  const plain = apply('az vm list -g rg'.split(' '), scope, env);
  assert.deepEqual(plain.argv, ['az', 'vm', 'list', '-g', 'rg', '--subscription', prod]);
  assert.deepEqual(plain.env, { PATH: '/bin', AZURE_CONFIG_DIR: '/az' });
  assert.deepEqual(apply(['az', 'vm', 'list', '--subscription', 'Prod Sub'], scope, env).argv, ['az', 'vm', 'list', '--subscription', 'Prod Sub']);
  assert.deepEqual(apply('az graph query -q Resources'.split(' '), scope, env).argv.slice(-2), ['--subscriptions', prod]);
  // These take no subscription, and name nothing outside the login itself.
  assert.deepEqual(apply('az account show'.split(' '), scope, env).argv, ['az', 'account', 'show']);
  for (const command of ['az vm list --subscription Personal',
    'az vm list --subscription Prod --subscription Personal',
    'az vm show --ids /subscriptions/99999999-2222-3333-4444-555555555555/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/x',
    'az monitor metrics list --resource /subscriptions/other-sub/resourceGroups/rg']) {
    assert.equal(apply(command.split(' '), scope, env).allowed, false, command);
  }
  assert.equal(apply(`az vm show --ids /subscriptions/${prod.toUpperCase()}/resourceGroups/rg`.split(' '), scope, env).allowed, true);
  assert.equal(apply('az vm list'.split(' '), { az: { subscriptions: [] } }, env).allowed, false);
});

// ---------------------------------------------------------------- what is in scope

const FOUND = {
  host: { platform: 'darwin' },
  tools: [
    { id: 'aws', category: 'cloud', label: 'AWS CLI', accounts: [{ name: 'work', active: true }] },
    { id: 'gcloud', category: 'cloud', label: 'Google Cloud CLI', signed_in: true,
      accounts: [{ kind: 'account', name: 'me@corp.com', project: 'prod-1', active: true }] },
    { id: 'az', category: 'cloud', label: 'Azure CLI', signed_in: true, accounts: [
      { kind: 'subscription', name: 'Prod Sub', id: 'sub-1', active: true },
      { kind: 'subscription', name: 'Sandbox', id: 'sub-2', active: false }] },
    { id: 'terraform', category: 'iac', label: 'Terraform', accounts: [] },
  ],
  apis: [
    { id: 'datadog', label: 'Datadog', host: 'api.datadoghq.com', login_from: ['the variable DD_API_KEY', 'the variable DD_APP_KEY'], settings: { site: 'datadoghq.com' } },
    { id: 'pagerduty', label: 'PagerDuty', host: 'api.pagerduty.com', login_from: ['the variable PAGERDUTY_TOKEN'], settings: { region: 'us' } },
  ],
  env_hints: [{ tool: 'datadog', name: 'DD_API_KEY' }, { tool: 'grafana', name: 'GRAFANA_URL' }],
};

test('everything found is in scope: the login in use for a cloud, every tool with an API login', () => {
  const scope = defaultScope(FOUND, {}, {});
  assert.deepEqual(scope.gcloud, { account: 'me@corp.com', projects: ['prod-1'] });
  assert.deepEqual(scope.az, { subscriptions: [{ name: 'Prod Sub', id: 'sub-1' }] });
  assert.deepEqual(scope.without, []);
  const inventory = decorate(FOUND, scope);
  const tool = (id) => inventory.tools.find((t) => t.id === id);
  assert.equal(tool('gcloud').runnable, true);
  assert.deepEqual(tool('gcloud').scope, { projects: ['prod-1'] });
  assert.deepEqual(tool('az').accounts.map((a) => [a.name, a.in_scope]), [['Prod Sub', true], ['Sandbox', false]]);
  assert.equal(tool('terraform').runnable, false);
  assert.equal(tool('api').runnable, true);
  assert.deepEqual(tool('api').accounts.map((a) => [a.name, a.in_scope]), [['datadog', true], ['pagerduty', true]]);
  const view = describe(inventory, scope);
  assert.deepEqual(view.runs, [
    'aws: profile work',
    'gcloud: project prod-1 as me@corp.com',
    'az: subscription Prod Sub',
    'Datadog: its API at api.datadoghq.com, with the login in the variable DD_API_KEY and the variable DD_APP_KEY',
    'PagerDuty: its API at api.pagerduty.com, with the login in the variable PAGERDUTY_TOKEN',
  ]);
  assert.equal(view.reads_logins, true);
  assert.deepEqual(view.found, ['Terraform']);
  // Datadog is no longer only "found": it is used, so it is not listed twice.
  assert.deepEqual(view.hinted, ['grafana']);
  // Decorating twice changes nothing.
  assert.deepEqual(decorate(inventory, scope).tools.filter((t) => t.id === 'api').length, 1);
});

test('a tool can be left out by name, and other accounts are named to bring them in', () => {
  const scope = defaultScope(FOUND, { without: 'datadog,az,nonsense', gcloudProject: 'prod-1,prod-2', azSubscription: 'Sandbox' }, {});
  assert.deepEqual(scope.without, ['datadog', 'az']);
  assert.equal(scope.az, undefined);
  assert.deepEqual(scope.gcloud.projects, ['prod-1', 'prod-2']);
  const inventory = decorate(FOUND, scope);
  const api = inventory.tools.find((t) => t.id === 'api');
  assert.deepEqual(api.accounts.map((a) => [a.name, a.in_scope]), [['datadog', false], ['pagerduty', true]]);
  const view = describe(inventory, scope);
  assert.ok(view.idle.some((line) => line.startsWith('Datadog: a login was found, and it was left out')));
  assert.ok(view.idle.some((line) => line.startsWith('az: found, but no subscription is in scope (found: Prod Sub, Sandbox; pass --az-subscription NAME)')));
  assert.deepEqual(defaultScope(FOUND, { azSubscription: 'sub-2' }, {}).az, { subscriptions: [{ name: 'Sandbox', id: 'sub-2' }] });
  assert.deepEqual(defaultScope(FOUND, { allAccounts: true }, {}).az.subscriptions.map((s) => s.name), ['Prod Sub', 'Sandbox']);
});

test('a scope chosen with an older version gains the new tools and keeps every choice it made', () => {
  const earlier = { aws: { profiles: ['narrow'], environment: false }, kubectl: { contexts: [] } };
  const merged = withNewTools(earlier, defaultScope(FOUND, {}, {}));
  assert.deepEqual(merged.aws, { profiles: ['narrow'], environment: false });
  assert.deepEqual(merged.kubectl, { contexts: [] });
  assert.deepEqual(merged.gcloud, { account: 'me@corp.com', projects: ['prod-1'] });
  assert.deepEqual(merged.without, []);
  const leftOut = withNewTools({ aws: earlier.aws, without: ['az', 'datadog'] }, defaultScope(FOUND, {}, {}));
  assert.equal(leftOut.az, undefined);
  assert.deepEqual(leftOut.without, ['az', 'datadog']);
});
