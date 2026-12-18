import assert from 'node:assert/strict';
import { test } from 'node:test';
import { modelsForPrefixes, pickerOptions } from '../src/components/ModelSelector';

const us = 'bedrock/us.amazon.ergo-1.0';
const global = 'bedrock/global.amazon.ergo-1.0';
const openrouter = 'amazon/ergo-1.0';
const ergoIds = (prefixes: string[] | null, extra: string[] = []) =>
  modelsForPrefixes(prefixes, extra).map(m => m.id).filter(id => id.includes('ergo'));

test('offers exactly the configured Bedrock profile; no implicit global fallback', () => {
  assert.deepEqual(ergoIds(['bedrock'], [us]), [us]);
  assert.deepEqual(ergoIds(['bedrock'], [global]), [global]);
  assert.deepEqual(ergoIds(['bedrock']), []);
});

test('OpenRouter has its own id; unresolved picker config advertises neither route', () => {
  assert.deepEqual(ergoIds(null, [openrouter]), [openrouter]);
  assert.deepEqual(ergoIds(null), []);
  assert.deepEqual(ergoIds(['vertex']), []);
});

test('a refresh error keeps cached rows; a cold error offers no deployment-only rows', () => {
  const config = { prefixes: ['bedrock'], extra_model_ids: [us, 'bedrock/claude-sonnet-5.5'] };
  const error = new Error('refresh failed');
  assert.deepEqual(pickerOptions(config, error), pickerOptions(config, null));
  assert.ok(pickerOptions(config, error).some(model => model.id === us));
  assert.ok(!pickerOptions(undefined, error).some(model => model.id.startsWith('bedrock/')));
  assert.deepEqual(pickerOptions(undefined, null), []);
});

test('mixed providers retain both Google routes and keep Vertex-only rows off OpenRouter', () => {
  const ids = modelsForPrefixes(['google', 'vertex']).map(m => m.id);
  assert.ok(ids.includes('google/gemini-4-neon'));
  assert.ok(ids.includes('vertex/gemini-4-neon'));
  assert.ok(ids.includes('vertex/gemini-3.5-flash-lite'));
  assert.ok(!modelsForPrefixes(null).some(m => m.id.startsWith('vertex/')));
  assert.ok(modelsForPrefixes(['bedrock']).some(m => m.id.startsWith('anthropic/')));
});
