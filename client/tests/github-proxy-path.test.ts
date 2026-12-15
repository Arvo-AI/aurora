import assert from 'node:assert/strict';
import { test } from 'node:test';
import { githubProxyPath } from '../src/lib/github-proxy-path';

test('supports browser operations and decoded repository full names', () => {
  assert.equal(githubProxyPath('HEAD', ['status']), '/github/status');
  assert.equal(githubProxyPath('GET', ['app', 'installations']), '/github/app/installations');
  assert.equal(githubProxyPath('PUT', ['repo-selections', 'example/.github', 'metadata']),
    '/github/repo-selections/example/.github/metadata');
  assert.equal(githubProxyPath('PUT', ['repo-selections', 'example', 'project', 'change-gating']),
    '/github/repo-selections/example/project/change-gating');
  assert.equal(githubProxyPath('POST', ['app', 'installations', '123', 'claim']),
    '/github/app/installations/123/claim');
});

test('rejects unlisted paths, methods, and malformed identifiers', () => {
  assert.equal(githubProxyPath('DELETE', ['status']), undefined);
  assert.equal(githubProxyPath('POST', ['webhook']), undefined);
  assert.equal(githubProxyPath('GET', ['app', 'install', 'callback']), undefined);
  assert.equal(githubProxyPath('GET', ['user-branches', 'example', '']), undefined);
  assert.equal(githubProxyPath('GET', ['user-branches', 'example', 'project', 'extra']), undefined);
  assert.equal(githubProxyPath('DELETE', ['app', 'installations', 'example']), undefined);
});
