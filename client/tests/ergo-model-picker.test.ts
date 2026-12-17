import assert from 'node:assert/strict';
import { test } from 'node:test';
import { modelsForPrefixes } from '../src/components/ModelSelector';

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
