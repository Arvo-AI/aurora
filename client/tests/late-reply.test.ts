import assert from 'node:assert/strict';
import { test } from 'node:test';
import { awaitsLateReply, holdsAwaitedRun, lateReplies, lateReplyCame, nextLookMs } from '../src/lib/late-reply';

const ask = { sender: 'user' };
const said = { sender: 'bot' };
const started = { sender: 'bot', toolCalls: [{ tool_name: 'manage_alert', output: { status: 'started' } }] };
const result = { sender: 'bot', late_reply: true };

test('a run started in the chat is waited for, whether its output came as JSON or as text', () => {
  assert.equal(awaitsLateReply([ask, started]), 1);
  assert.equal(awaitsLateReply([ask, said, ask, { sender: 'bot', toolCalls: [
    { tool_name: 'manage_alert', output: '{"status": "started"}' }] }, said]), 3);
});

test('it is still waited for after the person has said something else', () => {
  assert.equal(awaitsLateReply([ask, started, said, ask, said]), 1);
});

test('nothing is waited for when no run started, or once its result is in the chat', () => {
  assert.equal(awaitsLateReply([ask, { sender: 'bot', toolCalls: [{ tool_name: 'manage_alert', output: { status: 'already running' } }] }]), -1);
  assert.equal(awaitsLateReply([ask, { sender: 'bot', toolCalls: [{ tool_name: 'cloud_exec', output: 'status: started' }] }]), -1);
  assert.equal(awaitsLateReply([]), -1);
  assert.equal(awaitsLateReply([ask, started, said, result]), -1);
  assert.equal(awaitsLateReply([ask, started, said, ask, said, result]), -1);
});

test('a second run in the same chat is waited for after the first one answered', () => {
  assert.equal(awaitsLateReply([ask, started, said, result, ask, started, said]), 5);
});

test('the messages the turn itself saves are not the result', () => {
  // The turn is not saved yet, then it is, then the result is added.
  assert.equal(lateReplyCame([ask]), false);
  assert.equal(lateReplyCame([ask, started, said]), false);
  assert.equal(lateReplyCame([ask, started, said, result]), true);
  // The result of an earlier run is not the result of this one.
  assert.equal(lateReplyCame([ask, started, said, result, ask, started, said]), false);
  // It may already be there at the first look, and a follow-up may have been saved around it.
  assert.equal(lateReplyCame([ask, started, said, ask, result, said]), true);
});

test('it looks every 10 seconds at first, then every 30, and for longer than a run may take', () => {
  assert.equal(nextLookMs(0), 10_000);
  assert.equal(nextLookMs(5 * 60_000 - 1), 10_000);
  assert.equal(nextLookMs(5 * 60_000), 30_000);
  // The run's own limit is an hour by default and three at most.
  assert.equal(nextLookMs(61 * 60_000), 30_000);
  assert.equal(nextLookMs(181 * 60_000), 30_000);
  assert.equal(nextLookMs(195 * 60_000), null);
});

test('a run from days ago whose result never came is not waited for again', () => {
  const at = Date.parse('2027-01-01T12:00:00');
  const old = { sender: 'bot', toolCalls: [{ tool_name: 'manage_alert', output: { status: 'started' }, timestamp: '2027-01-01T12:00:00' }] };
  assert.equal(awaitsLateReply([ask, old, said], at + 60_000), 1);
  // The stored time has no zone, so a day is allowed on top of the longest wait.
  assert.equal(awaitsLateReply([ask, old, said], at + 26 * 60 * 60_000), 1);
  assert.equal(awaitsLateReply([ask, old, said], at + 28 * 60 * 60_000), -1);
  // A time that cannot be read is no reason to stop.
  assert.equal(awaitsLateReply([ask, { sender: 'bot', toolCalls: [{ tool_name: 'manage_alert', output: { status: 'started' }, timestamp: 'soon' }] }], at), 1);
});

const RUN_A = 'a'.repeat(32);
const RUN_B = 'b'.repeat(32);
const startedRun = (run: string) => ({ sender: 'bot', toolCalls: [
  { tool_name: 'manage_alert', output: `{"status": "started", "run": "${run}", "then": "It takes a few minutes."}` }] });
const resultOf = (run: string) => ({ sender: 'bot', late_reply: run });

test('a result belongs to the run it names, wherever it was saved', () => {
  // Saved before the turn that started its run: it is this run's result all the same.
  assert.equal(awaitsLateReply([ask, resultOf(RUN_A), startedRun(RUN_A)]), -1);
  assert.equal(lateReplyCame([ask, resultOf(RUN_A), startedRun(RUN_A)]), true);
  // The first run ended during the turn that started the second: its result sits below that start.
  const two = [ask, startedRun(RUN_A), ask, startedRun(RUN_B), resultOf(RUN_A)];
  assert.equal(awaitsLateReply(two), 3);
  assert.equal(lateReplyCame(two), false);
  assert.equal(awaitsLateReply([...two, resultOf(RUN_B)]), -1);
  assert.equal(lateReplyCame([...two, resultOf(RUN_B)]), true);
  // The stored chat does not have the turn that started the second run yet: its first run's result is not awaited.
  const storedBefore = [ask, startedRun(RUN_A), resultOf(RUN_A)];
  assert.equal(lateReplyCame(storedBefore), true);
  assert.equal(lateReplyCame(storedBefore, two), false);
  assert.equal(lateReplyCame([...two, resultOf(RUN_B)], two), true);
});

test('a stored chat without the turn that started the awaited run is not shown yet', () => {
  const page = [ask, startedRun(RUN_A), ask, startedRun(RUN_B)];
  // The first run's result is there, and the turn that started the second run is not.
  const before = [ask, startedRun(RUN_A), resultOf(RUN_A)];
  assert.equal(holdsAwaitedRun(before, page), false);
  assert.equal(holdsAwaitedRun([...before, resultOf(RUN_B)], page), false);
  assert.equal(holdsAwaitedRun([...before, ask, startedRun(RUN_B)], page), true);
});

test('a page that awaits no run with a name takes the stored chat as it is', () => {
  assert.equal(holdsAwaitedRun([ask], [ask, said]), true);
  assert.equal(holdsAwaitedRun([ask], [ask, started]), true);
  assert.equal(holdsAwaitedRun([ask], [ask, startedRun(RUN_A), resultOf(RUN_A)]), true);
});

test('the page can tell that the stored chat holds a result it does not show yet', () => {
  assert.equal(lateReplies([ask, startedRun(RUN_A), said]), 0);
  assert.equal(lateReplies([ask, startedRun(RUN_A), resultOf(RUN_A), ask, startedRun(RUN_B), result]), 2);
});
