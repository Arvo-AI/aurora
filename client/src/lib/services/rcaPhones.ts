/**
 * Phone numbers that get incident texts and may text Aurora back.
 */

export interface RCAPhone {
  id: number;
  /** Full number for people who may manage the list, masked for everyone else. */
  phone: string;
  is_verified: boolean;
  is_enabled: boolean;
  created_at: string;
  verified_at?: string;
  /** Present while the number waits to be confirmed, for people who may manage the list. */
  confirm_code?: string | null;
}

export interface RCAPhonesResponse {
  phones: RCAPhone[];
  /** Whether this Aurora install has texting set up at all. */
  configured: boolean;
  /** The number people text, in E.164. Empty when texting is not set up. */
  aurora_number: string;
}

export interface ConfirmStep {
  /** The number as Aurora stored it, e.g. +14155550123. */
  phone: string;
  code: string;
  aurora_number: string;
  instruction: string;
  expires_in_minutes: number;
}

async function send<T>(path: string, method: string, body?: unknown, fallback = 'Request failed'): Promise<T> {
  const response = await fetch(`/api/proxy/rca-phones${path}`, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({ error: fallback }));
    throw new Error(error.error || fallback);
  }
  return response.json();
}

export function listRCAPhones(): Promise<RCAPhonesResponse> {
  return send('', 'GET', undefined, 'Failed to fetch phone numbers');
}

/** Add a number. It stays pending until its code is texted to Aurora's number. */
export function addRCAPhone(phone: string, consent: boolean): Promise<ConfirmStep> {
  return send('/add', 'POST', { phone, consent }, 'Failed to add phone number');
}

/** A fresh code for a number that is still waiting to be confirmed. */
export function newRCAPhoneCode(phoneId: number): Promise<ConfirmStep> {
  return send(`/${phoneId}/code`, 'POST', {}, 'Failed to make a new code');
}

export function toggleRCAPhone(phoneId: number, isEnabled: boolean): Promise<void> {
  return send(`/${phoneId}/toggle`, 'POST', { is_enabled: isEnabled }, 'Failed to update phone number');
}

export function removeRCAPhone(phoneId: number): Promise<void> {
  return send(`/${phoneId}`, 'DELETE', undefined, 'Failed to remove phone number');
}
