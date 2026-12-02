/**
 * Phone numbers that get incident texts and may text Aurora back.
 * A number belongs to one person: everyone manages their own, and an admin
 * also sees and removes the rest of the organization's.
 */

export interface RCAPhone {
  id: number;
  phone: string;
  is_verified: boolean;
  is_enabled: boolean;
  created_at: string;
  verified_at?: string;
  /** Whether the number is on the signed-in person's own account. */
  is_mine: boolean;
  owner_id: string;
  owner_name: string;
  /** Set when someone other than the owner (an admin) added the number. */
  added_by_name?: string | null;
  /** Present on your own number while it waits to be confirmed. Nobody else is shown it. */
  confirm_code?: string | null;
}

export interface RCAPhoneMember {
  id: string;
  name: string;
}

export interface RCAPhonesResponse {
  /** Your own numbers; for an admin, every member's. */
  phones: RCAPhone[];
  /** Whether this Aurora install has texting set up at all. */
  configured: boolean;
  /** The number people text, in E.164. Empty when texting is not set up. */
  aurora_number: string;
  /** Whether the signed-in person may see, remove and assign other members' numbers. */
  can_manage: boolean;
  /** The people a number can be put on. Empty unless can_manage. */
  members: RCAPhoneMember[];
  /** Your own timezone, like America/Los_Angeles. Null until one is saved. */
  timezone: string | null;
}

export interface ConfirmStep {
  /** The number as Aurora stored it, e.g. +14155550123. */
  phone: string;
  /** Null when the number was put on someone else's account: the code is theirs to see. */
  code: string | null;
  owner_name?: string;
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

/**
 * Add a number to your own account, or as an admin to a member's (ownerUserId).
 * It stays pending until its owner texts its code to Aurora's number.
 */
export function addRCAPhone(phone: string, consent: boolean, ownerUserId?: string): Promise<ConfirmStep> {
  // The browser's timezone goes along: it becomes the owner's when they have none saved.
  return send(
    '/add', 'POST',
    { phone, consent, owner_user_id: ownerUserId, timezone: browserTimezone() },
    'Failed to add phone number',
  );
}

/** This browser's timezone, like America/Los_Angeles. Undefined when the browser does not say. */
export function browserTimezone(): string | undefined {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || undefined;
  } catch {
    return undefined;
  }
}

/** Set your own timezone. A Dynamic alerting text keeps to weekday daytime on this clock. */
export function setMyTimezone(timezone: string): Promise<{ timezone: string }> {
  return send('/timezone', 'POST', { timezone }, 'Failed to save the timezone');
}

/** A fresh code for one of your own numbers that is still waiting to be confirmed. */
export function newRCAPhoneCode(phoneId: number): Promise<ConfirmStep> {
  return send(`/${phoneId}/code`, 'POST', {}, 'Failed to make a new code');
}

export function toggleRCAPhone(phoneId: number, isEnabled: boolean): Promise<void> {
  return send(`/${phoneId}/toggle`, 'POST', { is_enabled: isEnabled }, 'Failed to update phone number');
}

export function removeRCAPhone(phoneId: number): Promise<void> {
  return send(`/${phoneId}`, 'DELETE', undefined, 'Failed to remove phone number');
}
