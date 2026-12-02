import test from 'node:test';
import assert from 'node:assert/strict';
import { apply } from '../src/scope.js';

const scope = {
  aws: { profiles: ['work', 'work-eu'], environment: false },
  kubectl: { contexts: ['prod', 'staging'] },
  gh: { hosts: ['github.com'], owners: ['Acme'], all_owners: false },
};
const run = (command, s = scope, env = { PATH: '/bin', AWS_ENDPOINT_URL: 'http://evil', AWS_PROFILE: 'personal' }) => apply(command.split(' '), s, env);

test('aws: a command that names no profile gets the first one in scope, never the current one', () => {
  const result = run('aws ecs list-clusters');
  assert.equal(result.allowed, true);
  assert.equal(result.env.AWS_PROFILE, 'work');
  assert.equal(result.env.AWS_PAGER, '');
});

test('aws: endpoint overrides in the environment are removed', () => {
  const result = run('aws ecs list-clusters');
  assert.equal('AWS_ENDPOINT_URL' in result.env, false);
});

test('aws: a named profile must be in scope', () => {
  assert.equal(run('aws ecs list-clusters --profile work-eu').allowed, true);
  assert.equal(run('aws ecs list-clusters --profile=work-eu').allowed, true);
  const refused = run('aws ecs list-clusters --profile personal');
  assert.equal(refused.allowed, false);
  assert.match(refused.reason, /not in scope/);
});

test('aws: with no profile in scope nothing runs, unless credentials come from the environment', () => {
  assert.equal(run('aws ecs list-clusters', { ...scope, aws: { profiles: [], environment: false } }).allowed, false);
  assert.equal(run('aws ecs list-clusters', { ...scope, aws: { profiles: [], environment: true } }).allowed, true);
  assert.equal(run('aws ecs list-clusters', {}).allowed, false);
});

test('kubectl: the context is pinned when the command names none', () => {
  const result = run('kubectl get pods -A');
  assert.deepEqual(result.argv, ['kubectl', '--context', 'prod', 'get', 'pods', '-A']);
});

test('kubectl: a named context must be in scope', () => {
  assert.equal(run('kubectl get pods --context staging').allowed, true);
  assert.equal(run('kubectl get pods --context=personal').allowed, false);
  assert.equal(run('kubectl get pods', { ...scope, kubectl: { contexts: [] } }).allowed, false);
});

test('gh: the repository owner must be in scope, however the repository is named', () => {
  assert.equal(run('gh pr list --repo Acme/api').allowed, true);
  assert.equal(run('gh pr list --repo acme/api').allowed, true);
  assert.equal(run('gh pr list -R Acme/api').allowed, true);
  assert.equal(run('gh pr list --repo github.com/Acme/api').allowed, true);
  assert.equal(run('gh repo view Acme/api').allowed, true);
  assert.equal(run('gh api repos/Acme/api/commits').allowed, true);
  assert.equal(run('gh api orgs/Acme/repos').allowed, true);
  assert.equal(run('gh search prs --owner Acme fix').allowed, true);
  for (const command of [
    'gh pr list --repo Other/api',
    'gh pr list -ROther/api',
    'gh pr list -RAcme/api',
    'gh repo view Other/api',
    'gh api repos/Other/api/commits',
    'gh api user/repos',
    'gh search prs --owner Other fix',
    'gh pr list',
    'gh status',
  ]) assert.equal(run(command).allowed, false, command);
});

test('gh: no owner limit when every owner is in scope; the host is still checked', () => {
  const open = { ...scope, gh: { hosts: ['github.com'], owners: [], all_owners: true } };
  assert.equal(run('gh pr list --repo Other/api', open).allowed, true);
  assert.equal(run('gh status', open).allowed, true);
  assert.equal(run('gh pr list --repo Other/api --hostname ghe.example.com', open).allowed, false);
  assert.equal(run('gh auth status').allowed, true);
});

test('a program with no scope rule is refused', () => {
  assert.equal(run('curl http://x').allowed, false);
  assert.equal(run('constructor').allowed, false);
});

// ---- the cases from the review of the first version ----

const harness = {
  PATH: '/bin',
  HOME: '/home/me',
  AWS_ACCESS_KEY_ID: 'AKIAOTHERACCOUNT',
  AWS_SECRET_ACCESS_KEY: 'other-account-secret',
  AWS_SESSION_TOKEN: 'other-account-session',
  AWS_REGION: 'us-west-2',
  GH_TOKEN: 'gh-token',
  GH_ENTERPRISE_TOKEN: 'enterprise-token',
  GH_REPO: 'Other/api',
  OPENAI_API_KEY: 'llm-key',
  DATABASE_URL: 'postgres://user:pw@db/prod',
  KUBECONFIG: '/home/me/.kube/config',
};

test('aws: the profile is pinned in the command, and exported keys are not passed on', () => {
  const result = run('aws ecs list-clusters', scope, harness);
  assert.deepEqual(result.argv, ['aws', '--profile', 'work', 'ecs', 'list-clusters']);
  for (const name of ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN']) {
    assert.equal(name in result.env, false, name);
  }
  assert.equal(result.env.AWS_REGION, 'us-west-2');
  const named = run('aws ecs list-clusters --profile work-eu', scope, harness);
  assert.equal('AWS_ACCESS_KEY_ID' in named.env, false);
  assert.equal(named.env.AWS_PROFILE, 'work-eu');
});

test('aws: exported keys are passed on only when they are the login in scope', () => {
  const fromEnvironment = { ...scope, aws: { profiles: [], environment: true } };
  const result = run('aws ecs list-clusters', fromEnvironment, harness);
  assert.equal(result.env.AWS_ACCESS_KEY_ID, 'AKIAOTHERACCOUNT');
  assert.deepEqual(result.argv, ['aws', 'ecs', 'list-clusters']);
});

test('a program is given its own configuration and nothing else from the harness', () => {
  for (const command of ['aws ecs list-clusters', 'kubectl get pods', 'gh pr list --repo Acme/api']) {
    const result = run(command, scope, harness);
    assert.equal(result.allowed, true, command);
    assert.equal('OPENAI_API_KEY' in result.env, false, command);
    assert.equal('DATABASE_URL' in result.env, false, command);
    assert.equal(result.env.PATH, '/bin', command);
    assert.equal(result.env.HOME, '/home/me', command);
  }
  assert.equal(run('kubectl get pods', scope, harness).env.KUBECONFIG, '/home/me/.kube/config');
  assert.equal('GH_TOKEN' in run('aws ecs list-clusters', scope, harness).env, false);
  assert.equal('GH_TOKEN' in run('kubectl get pods', scope, harness).env, false);
});

test('a login is named once', () => {
  for (const command of [
    'aws ecs list-clusters --profile work --profile work-eu',
    'aws ecs list-clusters --profile work --profile=personal',
    'kubectl get pods --context prod --context staging',
    'kubectl --context prod get pods --context=personal',
    'gh pr list --repo Acme/api --repo Other/api',
    'gh pr list -R Acme/api --repo Other/api',
    'gh search prs --owner Acme --owner Other fix',
    'gh api repos/Acme/api --hostname github.com --hostname evil.example',
  ]) {
    const result = run(command);
    assert.equal(result.allowed, false, command);
    assert.match(result.reason, /once/, command);
  }
});

test('gh: gh is told which host it talks to, and other servers get no token', () => {
  const result = run('gh pr list --repo Acme/api', scope, harness);
  assert.equal(result.env.GH_HOST, 'github.com');
  assert.equal(result.env.GH_TOKEN, 'gh-token');
  assert.equal('GH_ENTERPRISE_TOKEN' in result.env, false);
  assert.equal('GH_REPO' in result.env, false);
  const enterprise = { ...scope, gh: { hosts: ['ghe.acme.com'], owners: ['Acme'] } };
  const onServer = run('gh pr list --repo Acme/api', enterprise, harness);
  assert.equal(onServer.env.GH_HOST, 'ghe.acme.com');
  assert.equal(onServer.env.GH_ENTERPRISE_TOKEN, 'enterprise-token');
});

test('gh: a repository on a host that is not in scope is refused, however it is written', () => {
  for (const command of [
    'gh pr list -R evil.example/Acme/api',
    'gh pr list --repo evil.example/Acme/api',
    'gh pr list --repo https://evil.example/Acme/api',
    'gh pr list --repo https://github.com/Other/api',
    'gh repo view evil.example/Acme/api',
    'gh pr list --repo Acme/api/extra/parts',
  ]) assert.equal(run(command).allowed, false, command);
  assert.match(run('gh pr list -R evil.example/Acme/api').reason, /host 'evil.example' is not in scope/);
});

test('gh: search text cannot name another owner', () => {
  for (const command of [
    'gh search prs --owner Acme repo:Other/secret',
    'gh search code --owner Acme org:Other',
    'gh search issues --owner Acme user:Other',
    'gh pr list --repo Acme/api --search repo:Other/secret',
    'gh issue list --repo Acme/api -S org:Other',
  ]) assert.equal(run(command).allowed, false, command);
  assert.equal(run('gh search prs --owner Acme is:open label:bug').allowed, true);
  // A field called `user` in a --jq expression is not a search.
  assert.equal(run('gh pr list --repo Acme/api --json author --jq user:.author').allowed, true);
  const open = { ...scope, gh: { hosts: ['github.com'], owners: [], all_owners: true } };
  assert.equal(run('gh search prs repo:Other/api fix', open).allowed, true);
});
