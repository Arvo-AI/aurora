'use client';

import { apiRequest } from '@/lib/services/api-client';

export type RedisAuth = 'password' | 'entra';
export type RedisLoginAccess = 'read_only' | 'can_write' | 'unknown';

export interface RedisInstance {
  accountId: string;
  displayName: string;
  allowed: boolean;
  name?: string | null;
  host?: string;
  port?: number;
  tls?: boolean;
  auth?: RedisAuth;
  username?: string | null;
  clientId?: string | null;
  version?: string | null;
  engine?: string | null;
  mode?: string | null;
  loginAccess?: RedisLoginAccess | null;
  validatedAt?: string | null;
  /** Whether it answered when the page loaded. Missing right after a save. */
  /** null: the status check ran out of time before this instance answered. */
  valid?: boolean | null;
  error?: string;
}

export interface RedisStatus {
  connected: boolean;
  instances: RedisInstance[];
  /** The Redis ACL rules a login for Aurora needs, as the server defines them. */
  aclRules?: string;
}

export interface RedisConnectPayload {
  name?: string;
  host: string;
  port?: number | string;
  tls: boolean;
  auth: RedisAuth;
  username?: string;
  password?: string;
  tenantId?: string;
  clientId?: string;
  clientSecret?: string;
}

const API = '/api/redis';

export const redisService = {
  async getStatus(): Promise<RedisStatus> {
    const data = await apiRequest<RedisStatus>(`${API}/status`, { cache: 'no-store' });
    return { connected: Boolean(data?.connected), instances: data?.instances ?? [], aclRules: data?.aclRules };
  },

  async connect(payload: RedisConnectPayload): Promise<RedisStatus & { replaced?: boolean; accountId?: string }> {
    return apiRequest(`${API}/connect`, {
      method: 'POST',
      body: JSON.stringify(payload),
      cache: 'no-store',
      // The login is checked against the instance before it is saved.
      timeout: 45_000,
      // A retry would check and save a second time.
      retries: 0,
    });
  },

  async remove(accountId: string): Promise<RedisStatus> {
    return apiRequest(`/api/connected-accounts/redis?account=${encodeURIComponent(accountId)}`, {
      method: 'DELETE',
      cache: 'no-store',
      retries: 0,
    });
  },
};
