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
  assert.equal(run('gh pr list -RAcme/api').allowed, true);
  assert.equal(run('gh pr list --repo github.com/Acme/api').allowed, true);
  assert.equal(run('gh repo view Acme/api').allowed, true);
  assert.equal(run('gh api repos/Acme/api/commits').allowed, true);
  assert.equal(run('gh api orgs/Acme/repos').allowed, true);
  assert.equal(run('gh search prs --owner Acme fix').allowed, true);
  for (const command of [
    'gh pr list --repo Other/api',
    'gh pr list -ROther/api',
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
