import { test } from 'node:test';
import assert from 'node:assert/strict';
import { detect, summarize } from '../src/detect.js';

const HOME = '/home/u';
const CWD = '/home/u/proj';
const NOW = new Date('2026-01-02T03:04:05.000Z');

const ok = (stdout = '', stderr = '') => ({ code: 0, stdout, stderr, timedOut: false });
const fail = (code = 1, stderr = '') => ({ code, stdout: '', stderr, timedOut: false });

// Builds the injectable functions from small in-memory maps.
function fakes({ bins = {}, runs = {}, files = {}, dirs = {}, extraPaths = [], env = {}, cwd = CWD } = {}) {
  const calls = [];
  return {
    calls,
    options: {
      cwd,
      home: HOME,
      env,
      now: () => NOW,
      which: async (bin) => bins[bin] ?? null,
      run: async (bin, args) => {
        const key = [bin, ...args].join(' ');
        calls.push(key);
        const r = runs[key];
        return typeof r === 'function' ? r() : r ?? fail(1);
      },
      readFile: async (p) => files[p] ?? null,
      exists: async (p) => p in files || p in dirs || extraPaths.includes(p),
      listDir: async (p) => dirs[p] ?? [],
    },
  };
}

const find = (result, id) => result.tools.find((t) => t.id === id);

test('nothing installed: empty result, no throw', async () => {
  const { options } = fakes();
  const result = await detect(options);
  assert.equal(result.schema, 1);
  assert.equal(result.collected_at, NOW.toISOString());
  assert.deepEqual(result.tools, []);
  assert.deepEqual(result.env_hints, []);
  assert.deepEqual(result.config_hints, []);
  assert.deepEqual(result.mcp_servers, []);
  assert.equal(result.repo, null);
});

test('injected functions that throw do not make detect throw', async () => {
  const boom = async () => {
    throw new Error('boom');
  };
  const result = await detect({ cwd: CWD, home: HOME, env: {}, run: boom, which: boom, readFile: boom, exists: boom, listDir: boom });
  assert.deepEqual(result.tools, []);
  assert.equal(result.repo, null);
});

test('aws: only the active profile is probed with sts and gets an account id', async () => {
  const { options, calls } = fakes({
    env: { AWS_PROFILE: 'prod' },
    bins: { aws: '/usr/bin/aws' },
    files: { [`${HOME}/.aws/config`]: '[default]\nregion = us-east-1\n\n[profile prod]\nregion = eu-west-1\nsso_start_url = https://x\n' },
    runs: {
      'aws --version': ok('aws-cli/2.15.0 Python/3.11\n'),
      'aws configure list-profiles': ok('default\nprod\n'),
      'aws sts get-caller-identity --output json --profile prod': ok(
        JSON.stringify({ UserId: 'AIDASECRETUSERID', Account: '123456789012', Arn: 'arn:aws:iam::123456789012:user/x' }),
      ),
    },
  });
  const result = await detect(options);
  const aws = find(result, 'aws');
  assert.equal(aws.version, 'aws-cli/2.15.0 Python/3.11');
  assert.equal(aws.signed_in, true);
  assert.deepEqual(aws.accounts, [
    { kind: 'profile', name: 'default', region: 'us-east-1', account_id: null, active: false },
    { kind: 'profile', name: 'prod', region: 'eu-west-1', account_id: '123456789012', active: true },
  ]);
  assert.equal(calls.filter((c) => c.startsWith('aws sts')).length, 1);
  assert.ok(calls.includes('aws sts get-caller-identity --output json --profile prod'));
  assert.ok(!JSON.stringify(result).includes('AIDASECRETUSERID'));
});

test('aws: falls back to config sections, default is active, failing sts means signed_in false', async () => {
  const { options } = fakes({
    bins: { aws: '/usr/bin/aws' },
    files: { [`${HOME}/.aws/config`]: '[default]\nregion = ca-central-1\n[profile dev]\n[sso-session corp]\nsso_region = us-east-1\n' },
    runs: { 'aws sts get-caller-identity --output json --profile default': fail(255, 'expired') },
  });
  const aws = find(await detect(options), 'aws');
  assert.equal(aws.signed_in, false);
  assert.deepEqual(aws.accounts.map((a) => a.name), ['default', 'dev']);
  assert.equal(aws.accounts[0].active, true);
  assert.equal(aws.accounts[0].account_id, null);
  assert.equal(aws.accounts[0].region, 'ca-central-1');
});

test('kubectl: contexts with and without a namespace column, signed_in stays null', async () => {
  const output = [
    '*         prod-cluster   eks-prod   user-a   payments',
    '          staging        eks-stg    user-b',
    '          dev            kind-dev   kind-dev  default',
  ].join('\n');
  const { options, calls } = fakes({
    bins: { kubectl: '/usr/local/bin/kubectl' },
    runs: { 'kubectl config get-contexts --no-headers': ok(output) },
  });
  const kubectl = find(await detect(options), 'kubectl');
  assert.equal(kubectl.signed_in, null);
  assert.deepEqual(kubectl.accounts, [
    { kind: 'context', name: 'prod-cluster', cluster: 'eks-prod', namespace: 'payments', active: true },
    { kind: 'context', name: 'staging', cluster: 'eks-stg', namespace: null, active: false },
    { kind: 'context', name: 'dev', cluster: 'kind-dev', namespace: 'default', active: false },
  ]);
  assert.ok(!calls.some((c) => c.includes('--raw')));
});

test('gh: new "account" format on stderr', async () => {
  const text = 'github.com\n  ✓ Logged in to github.com account octocat (keyring)\n  - Active account: true\n';
  const { options, calls } = fakes({
    bins: { gh: '/usr/bin/gh' },
    runs: { 'gh auth status': { code: 0, stdout: '', stderr: text, timedOut: false } },
  });
  const gh = find(await detect(options), 'gh');
  assert.equal(gh.signed_in, true);
  assert.deepEqual(gh.accounts, [{ kind: 'host', name: 'github.com', user: 'octocat', active: true }]);
  assert.ok(!calls.some((c) => c.includes('token')));
});

test('gh: old "as" format on stdout, and logged-out state', async () => {
  const old = fakes({
    bins: { gh: '/usr/bin/gh' },
    runs: { 'gh auth status': ok('github.com\n  ✓ Logged in to github.com as hubot (oauth_token)\n') },
  });
  const gh = find(await detect(old.options), 'gh');
  assert.equal(gh.signed_in, true);
  assert.equal(gh.accounts[0].user, 'hubot');

  const out = fakes({
    bins: { gh: '/usr/bin/gh' },
    runs: { 'gh auth status': fail(1, 'You are not logged into any GitHub hosts.') },
  });
  const loggedOut = find(await detect(out.options), 'gh');
  assert.equal(loggedOut.signed_in, false);
  assert.deepEqual(loggedOut.accounts, []);
});

test('gcloud and az identities', async () => {
  const { options } = fakes({
    bins: { gcloud: '/g', az: '/a' },
    runs: {
      'gcloud config list --format=json': ok(JSON.stringify({ core: { account: 'me@corp.com', project: 'proj-1' } })),
      'az account list -o json': ok(JSON.stringify([
        { name: 'Prod Sub', id: 'sub-id-1', isDefault: true, user: { name: 'me@corp.com' } },
        { name: 'Sandbox', id: 'sub-id-2', isDefault: false },
      ])),
    },
  });
  const result = await detect(options);
  assert.deepEqual(find(result, 'gcloud').accounts, [{ kind: 'account', name: 'me@corp.com', project: 'proj-1', active: true }]);
  assert.equal(find(result, 'gcloud').signed_in, true);
  // Every subscription of the login, with the one az would use marked.
  assert.deepEqual(find(result, 'az').accounts, [
    { kind: 'subscription', name: 'Prod Sub', id: 'sub-id-1', active: true },
    { kind: 'subscription', name: 'Sandbox', id: 'sub-id-2', active: false },
  ]);
  assert.equal(find(result, 'az').signed_in, true);
});

test('a version probe that times out leaves version null but keeps the tool', async () => {
  const { options } = fakes({
    bins: { git: '/usr/bin/git', terraform: '/usr/bin/terraform' },
    runs: {
      'git --version': { code: null, stdout: '', stderr: '', timedOut: true },
      'terraform -version': ok('Terraform v1.7.0\non darwin_arm64\n'),
    },
  });
  const result = await detect(options);
  assert.equal(find(result, 'git').version, null);
  assert.equal(find(result, 'git').path, '/usr/bin/git');
  assert.equal(find(result, 'terraform').version, 'Terraform v1.7.0');
  assert.deepEqual(result.tools.map((t) => t.id), ['git', 'terraform']); // code before iac
});

test('env hints report names, never values', async () => {
  const secret = 'sk_live_SUPER_SECRET_VALUE_123';
  const { options } = fakes({
    env: { DD_API_KEY: secret, SENTRY_AUTH_TOKEN: secret, GITHUB_TOKEN: '', VAULT_ADDR: 'https://vault.internal:8200', UNRELATED: secret },
  });
  const result = await detect(options);
  assert.deepEqual(result.env_hints, [
    { name: 'DD_API_KEY', tool: 'datadog' },
    { name: 'SENTRY_AUTH_TOKEN', tool: 'sentry' },
    { name: 'VAULT_ADDR', tool: 'vault' },
  ]);
  const serialized = JSON.stringify(result);
  assert.ok(!serialized.includes(secret));
  assert.ok(!serialized.includes('vault.internal'));
});

test('config hints are existence-only with ~ paths', async () => {
  const { options } = fakes({ files: { [`${HOME}/.kube/config`]: 'clusters: secret-stuff' }, extraPaths: [`${HOME}/.config/datadog-ci`] });
  const result = await detect(options);
  assert.deepEqual(result.config_hints, [
    { path: '~/.config/datadog-ci', tool: 'datadog' },
    { path: '~/.kube/config', tool: 'kubectl' },
  ]);
  assert.ok(!JSON.stringify(result).includes('secret-stuff'));
});

test('mcp servers: names from all three files, nothing else leaks', async () => {
  const leak = 'LEAKME';
  const server = (cmd) => ({ command: cmd, args: [leak], env: { TOKEN: leak }, url: `https://${leak}.example`, headers: { Authorization: leak } });
  const { options } = fakes({
    cwd: CWD,
    files: {
      [`${HOME}/.claude.json`]: JSON.stringify({
        mcpServers: { slack: server('npx'), 'my-pagerduty': server('uvx') },
        projects: { '/p1': { mcpServers: { 'sentry-mcp': server('x'), slack: server('y') } }, '/p2': {} },
      }),
      [`${HOME}/.cursor/mcp.json`]: JSON.stringify({ mcpServers: { grafana: server('z') } }),
      [`${CWD}/.mcp.json`]: JSON.stringify({ mcpServers: { 'incident-io': server('q'), mystery: server('r') } }),
    },
  });
  const result = await detect(options);
  assert.deepEqual(result.mcp_servers, [
    { agent: 'claude-code', name: 'slack', tool: 'slack' },
    { agent: 'claude-code', name: 'my-pagerduty', tool: 'pagerduty' },
    { agent: 'claude-code', name: 'sentry-mcp', tool: 'sentry' },
    { agent: 'cursor', name: 'grafana', tool: 'grafana' },
    { agent: 'project', name: 'incident-io', tool: 'incidentio' },
    { agent: 'project', name: 'mystery', tool: null },
  ]);
  assert.ok(!JSON.stringify(result).includes(leak));
});

test('unparseable MCP files are ignored', async () => {
  const { options } = fakes({ files: { [`${HOME}/.claude.json`]: '{not json', [`${CWD}/.mcp.json`]: '[]' } });
  assert.deepEqual((await detect(options)).mcp_servers, []);
});

test('repo: https remote with embedded credentials is stripped', async () => {
  const { options } = fakes({
    files: {
      [`${CWD}/.git/config`]: '[core]\n\tbare = false\n[remote "upstream"]\n\turl = https://other.com/x/y.git\n[remote "origin"]\n\turl = https://ci-user:p4ss@word@github.com/acme/widgets.git\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n',
    },
    dirs: {
      [CWD]: ['.git', 'main.tf', 'Dockerfile', 'charts', 'k8s', 'Jenkinsfile', 'README.md', 'Pulumi.yaml', 'serverless.yml', '.gitlab-ci.yml', '.circleci'],
    },
    extraPaths: [`${CWD}/.git`, `${CWD}/.github/workflows`],
  });
  const result = await detect(options);
  assert.equal(result.repo.remote_host, 'github.com');
  assert.equal(result.repo.remote_slug, 'acme/widgets');
  assert.deepEqual(result.repo.hints, [
    'circleci', 'docker', 'github-actions', 'gitlab-ci', 'helm', 'jenkins', 'kubernetes', 'pulumi', 'serverless', 'terraform',
  ]);
  const serialized = JSON.stringify(result);
  assert.ok(!serialized.includes('p4ss'));
  assert.ok(!serialized.includes('ci-user'));
});

test('repo: ssh remote, found by walking up from a subdirectory', async () => {
  const { options } = fakes({
    cwd: `${CWD}/packages/api`,
    files: { [`${CWD}/.git/config`]: '[remote "origin"]\n\turl = git@gitlab.com:group/sub/service.git\n' },
    dirs: { [CWD]: ['.git'] },
    extraPaths: [`${CWD}/.git`],
  });
  const { repo } = await detect(options);
  assert.equal(repo.remote_host, 'gitlab.com');
  assert.equal(repo.remote_slug, 'group/sub/service');
  assert.deepEqual(repo.hints, []);
});

test('repo: no .git below home gives null; home itself is not searched', async () => {
  const { options } = fakes({ files: { [`${HOME}/.git`]: 'dotfiles' } });
  assert.equal((await detect(options)).repo, null);
});

test('repo without an origin remote', async () => {
  const { options } = fakes({ files: { [`${CWD}/.git/config`]: '[core]\n\tbare = false\n' }, extraPaths: [`${CWD}/.git`] });
  const { repo } = await detect(options);
  assert.equal(repo.remote_host, null);
  assert.equal(repo.remote_slug, null);
});

test('summarize returns a short plain-text string', async () => {
  const { options } = fakes({
    env: { AWS_PROFILE: 'prod', DD_API_KEY: 'x' },
    bins: { aws: '/a', kubectl: '/k', gh: '/g', git: '/git' },
    files: { [`${HOME}/.aws/config`]: '[profile prod]\nregion = us-east-1\n', [`${CWD}/.git/config`]: '[remote "origin"]\n\turl = git@github.com:acme/app.git\n' },
    extraPaths: [`${CWD}/.git`],
    runs: {
      'aws configure list-profiles': ok('prod\n'),
      'aws sts get-caller-identity --output json --profile prod': ok('{"Account":"111122223333"}'),
      'kubectl config get-contexts --no-headers': ok('* ctx cl user ns\n'),
      'gh auth status': ok('Logged in to github.com account me (keyring)\n'),
    },
  });
  const text = summarize(await detect(options));
  assert.equal(typeof text, 'string');
  assert.ok(text.split('\n').length < 25);
  assert.ok(text.includes('111122223333'));
  assert.ok(text.includes('me@github.com'));
  assert.equal(typeof summarize(await detect(fakes().options)), 'string');
  assert.equal(typeof summarize(null), 'string');
});
