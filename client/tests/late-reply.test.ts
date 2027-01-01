import assert from 'node:assert/strict';
import { test } from 'node:test';
import { awaitsLateReply } from '../src/lib/late-reply';

const ask = { sender: 'user' };
const started = { sender: 'bot', toolCalls: [{ tool_name: 'manage_alert', output: { status: 'started' } }] };

test('a run started in the latest turn is waited for, whether its output came as JSON or as text', () => {
  assert.equal(awaitsLateReply([ask, started]), 0);
  assert.equal(awaitsLateReply([ask, { sender: 'bot' }, ask, { sender: 'bot', toolCalls: [
    { tool_name: 'manage_alert', output: '{"status": "started"}' }] }, { sender: 'bot' }]), 2);
});

test('nothing is waited for once the person has said something else, or when no run started', () => {
  assert.equal(awaitsLateReply([ask, started, ask, { sender: 'bot' }]), -1);
  assert.equal(awaitsLateReply([ask, { sender: 'bot', toolCalls: [{ tool_name: 'manage_alert', output: { status: 'already running' } }] }]), -1);
  assert.equal(awaitsLateReply([ask, { sender: 'bot', toolCalls: [{ tool_name: 'cloud_exec', output: 'status: started' }] }]), -1);
  assert.equal(awaitsLateReply([]), -1);
});
