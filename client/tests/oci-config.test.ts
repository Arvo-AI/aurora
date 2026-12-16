// Run from client/ on Node 24. The import has no extension, so Node needs a resolve hook that adds ".ts":
//   node --import 'data:text/javascript,import{registerHooks}from"node:module";registerHooks({resolve:(s,c,n)=>{try{return n(s,c)}catch(e){if(s.startsWith("."))return n(s+".ts",c);throw e}}})' --test tests/oci-config.test.ts
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { EMPTY_OCI_FORM, buildConnectPayload, parseOciConfigSnippet } from '../src/lib/oci-config';

const TENANCY = 'ocid1.tenancy.oc1..aaaaaaaaba3pv6wkcr4jqae5f15p2b2m2yt2j6rx32uzr4h25vqstifsfdsq';
const USER = 'ocid1.user.oc1..aaaaaaaaxzpvdx2wlnmy7e5gmpbv6yv4ae3qoe6thgqfvj4s6f3w5r7c3apa';
const FINGERPRINT = '20:3b:97:13:55:1c:5b:0d:d3:37:d8:50:4e:c5:3a:34';
const KEY = '-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n';

const SNIPPET = `[DEFAULT]
user=${USER}
fingerprint=${FINGERPRINT}
tenancy=${TENANCY}
region=us-ashburn-1
key_file=<path to your private keyfile> # TODO
pass_phrase=hunter2
`;

test('the console snippet fills user, fingerprint, tenancy and region, and nothing else', () => {
  assert.deepEqual(parseOciConfigSnippet(SNIPPET), {
    user: USER, fingerprint: FINGERPRINT, tenancy: TENANCY, region: 'us-ashburn-1',
  });
});

test('comments, blank lines, CRLF, spaces and a missing header are fine', () => {
  const text = `# from the console\r\n\r\n  user = ${USER}  \r\n; note\r\nREGION=eu-frankfurt-1\r\ntenancy=\r\n`;
  assert.deepEqual(parseOciConfigSnippet(text), { user: USER, region: 'eu-frankfurt-1' });
});

test('only the first profile is read', () => {
  assert.equal(parseOciConfigSnippet(`${SNIPPET}\n[OTHER]\nregion=uk-london-1\n`).region, 'us-ashburn-1');
  assert.deepEqual(parseOciConfigSnippet(`user=${USER}\n[SECOND]\nregion=uk-london-1\n`), { user: USER });
});

test('text that is not a config snippet fills nothing', () => {
  assert.deepEqual(parseOciConfigSnippet(KEY), {});
  assert.deepEqual(parseOciConfigSnippet(''), {});
});

test('the payload trims text fields, omits empty ones and sends the key and passphrase as given', () => {
  const values = {
    ...EMPTY_OCI_FORM, tenancyOcid: ` ${TENANCY}\n`, userOcid: USER, region: ' us-ashburn-1 ', privateKey: KEY,
    fingerprint: '   ',
  };
  assert.deepEqual(buildConnectPayload(values), {
    tenancyOcid: TENANCY, userOcid: USER, region: 'us-ashburn-1', privateKey: KEY,
  });
  assert.deepEqual(buildConnectPayload({ ...values, passphrase: ' p w ', fingerprint: FINGERPRINT, defaultCompartmentOcid: TENANCY }), {
    tenancyOcid: TENANCY, userOcid: USER, region: 'us-ashburn-1', privateKey: KEY,
    passphrase: ' p w ', fingerprint: FINGERPRINT, defaultCompartmentOcid: TENANCY,
  });
});
