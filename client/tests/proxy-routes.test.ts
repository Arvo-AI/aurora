import assert from 'node:assert/strict';
import { test } from 'node:test';
import { buildBackendUrl, configuredBackendTarget, fetchBackend } from '../src/lib/backend-url';
import { isSafePathSegment, resolveProxyRoute } from '../src/lib/proxy-routes';

const base = 'https://backend.example/internal';

test('scoped routes require the listed verb and preserve supported identifier shapes', () => {
  assert.equal(resolveProxyRoute('/aws', 'HEAD', ['env', 'check']), '/aws/env/check');
  assert.equal(resolveProxyRoute('/aws', 'DELETE', ['env', 'check']), null);
  assert.equal(resolveProxyRoute('/aws', 'GET', ['unlisted']), null);
  assert.equal(resolveProxyRoute('/api/org/teams', 'GET'), '/api/org/teams');
  assert.equal(resolveProxyRoute('/api/rca-emails', 'POST', ['17', 'toggle']), '/api/rca-emails/17/toggle');
  assert.equal(resolveProxyRoute('/api/rca-emails', 'POST', ['name', 'toggle']), null);
  assert.equal(resolveProxyRoute('/gitlab', 'PUT', ['repo-selections', 'group/subgroup/my repo', 'metadata']),
    '/gitlab/repo-selections/group/subgroup/my%20repo/metadata');
  assert.equal(resolveProxyRoute('/gitlab', 'PUT', ['repo-selections', 'group', 'subgroup', 'repo', 'metadata']),
    '/gitlab/repo-selections/group/subgroup/repo/metadata');
  assert.equal(resolveProxyRoute('/api/memory', 'GET', ['entries', 'two/parts']), null);
  assert.equal(resolveProxyRoute('/slack/channels', 'POST', ['events']), null);
});

test('invalid path components fail closed before a URL is constructed', () => {
  for (const value of ['', '.', '..', 'a/b', 'name?', 'name#', 'a\\b', 'a\n', '%2f', '\ud800']) {
    assert.equal(isSafePathSegment(value), false);
  }
  for (const path of ['relative', '//other.example', '/a/../b', '/a//b', '/a/%2F', '/a/%', '/a?q']) {
    assert.equal(buildBackendUrl(base, path, new URLSearchParams()), null);
  }
});

test('configured origins keep their path prefix and query strings stay separate', () => {
  const qs = new URLSearchParams([['repo', 'org/repo'], ['tag', 'a'], ['tag', 'b']]);
  const url = buildBackendUrl(base, '/repo/green%20team', qs)!;
  assert.equal(url.pathname, '/internal/repo/green%20team');
  assert.deepEqual([...url.searchParams], [...qs]);
  assert.equal(configuredBackendTarget(base, url.href)?.href, url.href);
  for (const input of ['https://elsewhere.example/internal/status', 'https://backend.example/internal2/status',
    'https://user@backend.example/internal/status', base + '/path#fragment', base + '/folder/../status']) {
    assert.equal(configuredBackendTarget(base, input), null);
  }
});

test('a BACKEND_URL written with a trailing slash still reaches the same backend paths', () => {
  for (const slashed of ['https://backend.example/', 'https://backend.example/internal/']) {
    const plain = slashed.slice(0, -1);
    assert.equal(configuredBackendTarget(slashed, slashed + '/status?x=1')?.href, plain + '/status?x=1');
    assert.equal(configuredBackendTarget(slashed, plain + '/status')?.href, plain + '/status');
    assert.equal(configuredBackendTarget(slashed, slashed + '//status'), null);
    assert.equal(configuredBackendTarget(slashed, slashed + '/folder//status'), null);
    assert.equal(configuredBackendTarget(slashed, slashed + '/folder/../status'), null);
  }
  assert.equal(configuredBackendTarget('https://backend.example', 'https://backend.example//status'), null);
  assert.equal(configuredBackendTarget(base, base + '//status'), null);
});

test('only a single same-origin slash correction can receive the credential a second time', async () => {
  const url = new URL(base + '/sessions?q=1');
  const options = { method: 'POST', body: '{}', headers: { 'X-Internal-Secret': 'test-fixture' } };
  const destinations: string[] = [];
  let location = '';
  let redirectEveryTime = false;
  const send: typeof fetch = async (target, init) => {
    destinations.push(String(target));
    assert.equal(init?.redirect, 'manual');
    assert.equal(new Headers(init.headers).get('X-Internal-Secret'), 'test-fixture');
    if (destinations.length === 1 || redirectEveryTime) return new Response(null, { status: 308, headers: { location } });
    return new Response(null, { status: 204 });
  };
  for (location of ['https://elsewhere.example/next', '/other', '/internal/sessions/?q=2', 'https://[invalid']) {
    destinations.length = 0;
    assert.equal((await fetchBackend(url, options, send)).status, 502);
    assert.deepEqual(destinations, [url.href]);
  }
  location = '/internal/sessions/?q=1';
  destinations.length = 0;
  assert.equal((await fetchBackend(url, options, send)).status, 204);
  assert.deepEqual(destinations, [url.href, new URL(location, url).href]);
  redirectEveryTime = true;
  destinations.length = 0;
  assert.equal((await fetchBackend(url, options, send)).status, 502);
  assert.equal(destinations.length, 2);
});

test('pathname controls remain data only inside an independently constructed query', async () => {
  const { hasUnsafePathname } = await import('../src/lib/backend-path');
  for (const component of ['report#draft', 'file?preview', 'literal%value']) {
    assert.equal(isSafePathSegment(component), false);
    assert.equal(hasUnsafePathname('/fixtures/' + encodeURIComponent(component)), true);
  }
  assert.equal(hasUnsafePathname('/fixtures/' + encodeURIComponent('team space')), false);
  // Trailing spaces and control characters are trimmed before the last part is read.
  assert.equal(hasUnsafePathname('/fixtures/..\u0000 '), true);
  assert.equal(hasUnsafePathname('/fixtures/' + '\u0001'.repeat(50000) + 'x'), false);
  const result = buildBackendUrl(base, '/items/' + encodeURIComponent('team space') + '/status', new URLSearchParams({ q: 'a?b#c' }))!;
  assert.equal(result.pathname, '/internal/items/team%20space/status');
  assert.equal(result.searchParams.get('q'), 'a?b#c');
});
