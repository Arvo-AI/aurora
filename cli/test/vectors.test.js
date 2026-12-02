import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { check } from '../src/readonly.js';
import { apply } from '../src/scope.js';

// The same cases run against the server's copy of the rules
// (server/tests/services/laptop/test_readonly_vectors.py).
const vectors = JSON.parse(await readFile(new URL('./vectors.json', import.meta.url), 'utf8'));

// Every name the cases use is in scope, so a refusal here is about the shape
// of the command and never about which login it names.
const scope = {
  aws: { profiles: ['work', 'a', 'b'] },
  kubectl: { contexts: ['prod', 'scoped', 'other', 'a', 'b'] },
  gh: { hosts: ['github.com'], owners: [], all_owners: true },
  gcloud: { account: 'me@example.com', projects: ['work', 'p'] },
  az: { subscriptions: [{ name: 'Prod', id: '11111111-2222-3333-4444-555555555555' }] },
  without: [],
};

function runs(command) {
  const argv = Array.isArray(command) ? command : command.split(' ');
  if (!check(argv).allowed) return false;
  return apply(argv, scope, { PATH: '/bin' }).allowed;
}

test('every read in the shared cases runs', () => {
  assert.ok(vectors.allowed.length > 0);
  for (const command of vectors.allowed) assert.equal(runs(command), true, command);
});

test('every read that needs a space inside a word runs', () => {
  assert.ok(vectors.argv_cases.allowed.length > 0);
  for (const argv of vectors.argv_cases.allowed) assert.equal(runs(argv), true, argv.join(' '));
});

for (const [why, commands] of Object.entries({ ...vectors.refused, ...vectors.argv_cases.refused })) {
  test(`refused: ${why}`, () => {
    assert.ok(commands.length > 0);
    for (const command of commands) assert.equal(runs(command), false, String(command));
  });
}
