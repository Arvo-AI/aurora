import assert from 'node:assert/strict';
import { test } from 'node:test';
import { resolvedAfterReport, resolvedTime } from '../src/lib/incident-resolution';

const written = '2026-12-15T10:30:00+00:00';
const later = '2026-12-15T10:42:00+00:00';
const earlier = '2026-12-15T10:12:00+00:00';

test('a resolved incident shows its resolved time', () => {
  assert.equal(resolvedTime({ status: 'resolved', resolvedAt: later }), later);
});

test('an incident that is not resolved shows none, even with a stale time', () => {
  for (const status of ['investigating', 'analyzed', 'merged']) {
    assert.equal(resolvedTime({ status, resolvedAt: later }), null);
  }
  assert.equal(resolvedTime({ status: 'resolved' }), null);
  assert.equal(resolvedTime({ status: 'resolved', resolvedAt: 'not a time' }), null);
});

test('a report written before the resolve is marked', () => {
  assert.equal(resolvedAfterReport({ status: 'resolved', resolvedAt: later, summaryAt: written }), true);
});

test('a report written after the resolve is not', () => {
  assert.equal(resolvedAfterReport({ status: 'resolved', resolvedAt: earlier, summaryAt: written }), false);
  assert.equal(resolvedAfterReport({ status: 'resolved', resolvedAt: written, summaryAt: written }), false);
});

test('a report with no recorded time is not marked', () => {
  assert.equal(resolvedAfterReport({ status: 'resolved', resolvedAt: later }), false);
  assert.equal(resolvedAfterReport({ status: 'resolved', resolvedAt: later, summaryAt: null }), false);
  assert.equal(resolvedAfterReport({ status: 'resolved', resolvedAt: later, summaryAt: 'not a time' }), false);
  assert.equal(resolvedAfterReport({ status: 'analyzed', resolvedAt: later, summaryAt: written }), false);
});
