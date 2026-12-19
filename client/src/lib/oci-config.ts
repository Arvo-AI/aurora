// Pure helpers for the Oracle Cloud connect form. No imports, so
// tests/oci-config.test.ts runs on plain Node.

export const OCI_MAX_KEY_BYTES = 16384;

export const EMPTY_OCI_FORM = {
  tenancyOcid: '', userOcid: '', region: '', privateKey: '', passphrase: '', fingerprint: '', defaultCompartmentOcid: '',
};
export type OciFormValues = typeof EMPTY_OCI_FORM;

const SNIPPET_KEYS = ['user', 'fingerprint', 'tenancy', 'region'] as const;
export type OciSnippet = Partial<Record<(typeof SNIPPET_KEYS)[number], string>>;

/**
 * user, fingerprint, tenancy and region from the config preview the OCI console
 * shows after an API key is added. Only the first profile is read, and no other
 * line (key_file, pass_phrase) is ever copied out.
 */
export function parseOciConfigSnippet(text: string): OciSnippet {
  const found: OciSnippet = {};
  let started = false;
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#') || line.startsWith(';')) continue;
    if (line.startsWith('[') && started) break;
    started = true;
    const eq = line.indexOf('=');
    const key = SNIPPET_KEYS.find((known) => known === line.slice(0, eq).trim().toLowerCase());
    const value = line.slice(eq + 1).trim();
    if (eq > 0 && key && value) found[key] = value;
  }
  return found;
}

/** The body for POST /api/proxy/oci/connect: text fields trimmed, empty fields left out, the key and passphrase as given. */
export function buildConnectPayload(values: OciFormValues): Record<string, string> {
  const { privateKey, passphrase, ...text } = values;
  const fields = [...Object.entries(text).map(([name, value]) => [name, value.trim()]), ['privateKey', privateKey], ['passphrase', passphrase]];
  return Object.fromEntries(fields.filter(([, value]) => value));
}
