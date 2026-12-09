/**
 * Validated server-side environment variables.
 * Values are resolved lazily so module-level imports don't throw during
 * Next.js build (where runtime env vars aren't available).
 */

function required(name: string): string {
  const value = process.env[name];
  if (!value) {
    throw new Error(`Missing required environment variable: ${name}`);
  }
  return value;
}

export function validInternalSecret(value: string | undefined): value is string {
  return Boolean(value && value.trim() && new TextEncoder().encode(value).length >= 32);
}

export const env = {
  get BACKEND_URL() { return required('BACKEND_URL'); },
  get INTERNAL_API_SECRET() {
    const key = process.env.INTERNAL_API_SECRET;
    if (!validInternalSecret(key)) throw new Error('INTERNAL_API_SECRET is missing or shorter than 32 bytes. Set the same value for every Aurora service (generate one with `openssl rand -base64 32`) and restart.');
    return key;
  },
};
