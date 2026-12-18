import assert from 'node:assert/strict';
import { test } from 'node:test';
import { modelsForPrefixes } from '../src/components/ModelSelector';

const sonnet55 = 'bedrock/claude-sonnet-5.5';

test('Sonnet 5.5 is offered only when Bedrock supplies a routable profile', () => {
  const models = modelsForPrefixes(['bedrock'], [sonnet55]);
  assert.equal(models.find(m => m.id === sonnet55)?.displayName, 'Claude Sonnet 5.5');
  assert.ok(!models.some(m => m.displayName === 'Claude Sonnet 4.5'));
  for (const prefixes of [null, ['openai'], ['bedrock']]) {
    assert.ok(!modelsForPrefixes(prefixes).some(m => m.id === sonnet55));
  }
});
