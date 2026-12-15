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
  return Boolean(value && value.trim());
}

/** A missing internal secret is an error everywhere except AURORA_ENV=dev, as before. */
export function internalSecretOptional(): boolean {
  return (process.env.AURORA_ENV || 'production') === 'dev';
}

export const env = {
  get BACKEND_URL() { return required('BACKEND_URL'); },
  get INTERNAL_API_SECRET() {
    const key = process.env.INTERNAL_API_SECRET;
    if (validInternalSecret(key)) return key;
    if (internalSecretOptional()) return '';
    throw new Error('INTERNAL_API_SECRET is not set. Set the same value for every Aurora service (generate one with `openssl rand -base64 32`) and restart. Only AURORA_ENV=dev starts without it.');
  },
};
