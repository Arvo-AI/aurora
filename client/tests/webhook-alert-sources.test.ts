import assert from 'node:assert/strict';
import test from 'node:test';
import { connectionPhase, copyFields, investigates, WEBHOOK_ALERT_SOURCES } from '../src/lib/webhook-alert-sources';

const { gcpmonitoring, ocimonitoring, vercel, railway, rootly } = WEBHOOK_ALERT_SOURCES;

test('Google Cloud Monitoring shows the basic-auth user name and password', () => {
  const fields = copyFields(gcpmonitoring, {
    webhookUrl: 'https://api.example.test/gcpmonitoring/webhook/u1', username: 'aurora', webhookSecret: 's3cret',
  });
  assert.deepEqual(fields.map((f) => [f.label, f.value, f.secret]), [
    ['Endpoint URL', 'https://api.example.test/gcpmonitoring/webhook/u1', false],
    ['User name', 'aurora', false],
    ['Password', 's3cret', true],
  ]);
});

test('Railway shows the header to add, and the secret only inside its value', () => {
  const fields = copyFields(railway, {
    webhookUrl: 'https://api.example.test/railway/webhook/u1',
    headerName: 'Authorization', headerValue: 'Bearer s3cret', webhookSecret: 's3cret',
  });
  assert.deepEqual(fields.map((f) => [f.label, f.value, f.secret]), [
    ['Endpoint URL', 'https://api.example.test/railway/webhook/u1', false],
    ['Header name', 'Authorization', false],
    ['Header value', 'Bearer s3cret', true],
  ]);
});

test('Oracle Cloud Monitoring shows one URL with the password in it, as a secret', () => {
  const fields = copyFields(ocimonitoring, {
    webhookUrl: 'https://api.example.test/ocimonitoring/webhook/u1', username: 'aurora', webhookSecret: 's3cret',
    subscriptionUrl: 'https://aurora:s3cret@api.example.test/ocimonitoring/webhook/u1',
  });
  assert.deepEqual(fields.map((f) => [f.label, f.value, f.secret]), [
    ['Subscription URL', 'https://aurora:s3cret@api.example.test/ocimonitoring/webhook/u1', true],
  ]);
});

test('Vercel shows only the URL: its secret is never sent back', () => {
  const fields = copyFields(vercel, { webhookUrl: 'https://api.example.test/vercel/webhook/u1' });
  assert.deepEqual(fields.map((f) => f.label), ['Endpoint URL']);
});

test('Rootly shows only the URL, and offers no access to Rootly itself', () => {
  const fields = copyFields(rootly, { webhookUrl: 'https://api.example.test/rootly/webhook/u1' });
  assert.deepEqual(fields.map((f) => f.label), ['Endpoint URL']);
  assert.equal(rootly.secret, 'pasted');
  assert.equal(investigates(rootly), false);
});

test('every source says when its incidents are resolved', () => {
  for (const source of Object.values(WEBHOOK_ALERT_SOURCES)) {
    assert.ok(source.resolves.length > 0, source.id);
    assert.ok(source.steps.length > 0, source.id);
    for (const text of [source.firstRequest, source.afterNewSecret, source.rejected, source.connectedNote]) {
      assert.ok(text.length > 0, source.id);
    }
    assert.ok(source.waitingTitle.startsWith('Waiting for'), source.id);
  }
});

test('a stored secret is waiting until a request has passed the check against it', () => {
  assert.equal(connectionPhase(null), 'none');
  assert.equal(connectionPhase({ connected: false }), 'none');
  assert.equal(connectionPhase({ connected: false, pending: false }), 'none');
  assert.equal(connectionPhase({ connected: false, pending: true }), 'waiting');
  assert.equal(connectionPhase({ connected: true, pending: false }), 'connected');
});

test('each source says how an investigation gets beyond the alert, and what it is left with otherwise', () => {
  assert.equal(vercel.investigation?.access, 'token');
  assert.equal(gcpmonitoring.investigation?.access, 'connector');
  for (const source of [vercel, gcpmonitoring, ocimonitoring, railway]) {
    assert.ok(investigates(source), source.id);
    assert.match(source.investigation.without, /^Without (it|a token), alerts still open incidents/, source.id);
  }
});

test('a source read with a token says how to create one', () => {
  for (const source of [vercel, railway]) {
    const guide = source.investigation?.token;
    assert.ok(guide, source.id);
    assert.ok(guide.steps.length > 0 && guide.warning.length > 0, source.id);
  }
  // Vercel is read with its CLI, so its commands need an allow rule that matches them.
  const readRule = vercel.investigation?.token?.readRule;
  assert.ok(readRule);
  const rule = new RegExp(readRule.pattern);
  for (const command of ['vercel logs --project web --since 1h', 'vc ls web', 'vercel alerts inspect ag_1']) {
    assert.ok(rule.test(command), command);
  }
  assert.ok(!rule.test('echo vercel logs --project web'));
  // Railway is read through its API: no command runs, so there is no rule to add.
  assert.equal(railway.investigation?.token?.readRule, undefined);
  // Only Vercel needs to be told which team the token is for.
  assert.ok(vercel.investigation?.token?.scopeField);
  assert.equal(railway.investigation?.token?.scopeField, undefined);
});

test('a source investigated through another connector names that connector', () => {
  assert.deepEqual(
    [gcpmonitoring, ocimonitoring].map((s) => [s.investigation?.connector?.name, s.investigation?.connector?.href]),
    [['Google Cloud', '/gcp/auth'], ['Oracle Cloud', '/oci/onboarding']],
  );
});
