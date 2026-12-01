'use client';

import { apiRequest, apiErrorMessage } from '@/lib/services/api-client';

type UnknownRecord = Record<string, unknown>;

export type PostgresSslMode = 'disable' | 'prefer' | 'require' | 'verify-ca' | 'verify-full';

export interface PostgresStatus {
  connected: boolean;
  name?: string;
  host?: string;
  port?: number;
  database?: string;
  user?: string;
  sslmode?: PostgresSslMode;
  serverVersion?: string;
  canWrite?: boolean;
  validatedAt?: string;
  error?: string;
}

export interface PostgresConnectPayload {
  name: string;
  host: string;
  port: number;
  database: string;
  user: string;
  password: string;
  sslmode: PostgresSslMode;
}

export interface PostgresConnectResponse {
  success: boolean;
  name?: string;
  host?: string;
  port?: number;
  database?: string;
  user?: string;
  sslmode?: PostgresSslMode;
  serverVersion?: string;
  canWrite?: boolean;
  error?: string;
}

const API_BASE = '/api/postgres';

export const postgresService = {
  async getStatus(): Promise<PostgresStatus | null> {
    try {
      const data = await apiRequest<UnknownRecord>(`${API_BASE}/status`, {
        cache: 'no-store',
      });
      return {
        connected: Boolean(data?.connected),
        name: data?.name as string | undefined,
        host: data?.host as string | undefined,
        port: data?.port as number | undefined,
        database: data?.database as string | undefined,
        user: data?.user as string | undefined,
        sslmode: data?.sslmode as PostgresSslMode | undefined,
        serverVersion: data?.serverVersion as string | undefined,
        canWrite: data?.canWrite as boolean | undefined,
        validatedAt: data?.validatedAt as string | undefined,
        error: data?.error as string | undefined,
      };
    } catch (error) {
      console.error('[postgresService] Failed to fetch status:', error);
      return null;
    }
  },

  async connect(payload: PostgresConnectPayload): Promise<PostgresConnectResponse> {
    try {
      const result = await apiRequest<PostgresConnectResponse>(`${API_BASE}/connect`, {
        method: 'POST',
        body: JSON.stringify(payload),
        cache: 'no-store',
        retries: 0,
      });
      return result ?? { success: false };
    } catch (error) {
      console.error('[postgresService] Connect failed:', error);
      return {
        success: false,
        error: apiErrorMessage(error, 'Could not connect to the database.'),
      };
    }
  },
};
