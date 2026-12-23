'use client';

import { apiRequest } from '@/lib/services/api-client';

export interface SQLServerDatabase {
  accountId: string;
  displayName: string;
  allowed: boolean;
  name?: string | null;
  host?: string;
  port?: number;
  database?: string;
  username?: string;
  trustServerCertificate?: boolean;
  timeoutSeconds?: number;
  rowLimit?: number;
  version?: string | null;
  edition?: string | null;
  validatedAt?: string | null;
}

export interface SQLServerStatus {
  connected: boolean;
  databases: SQLServerDatabase[];
}

export interface SQLServerConnectPayload {
  name?: string;
  host: string;
  port?: number | string;
  database: string;
  username: string;
  /** Blank keeps the stored password of the same database. */
  password?: string;
  trustServerCertificate: boolean;
  timeoutSeconds?: number | string;
  rowLimit?: number | string;
}

export interface ApprovedQuery {
  id: number;
  name: string;
  description: string;
  sql: string;
  params: string[];
  /** The databases it may run on, of those you were granted. Empty with no others: every one. */
  databases: string[];
  /** How many more it is limited to that you were not granted. */
  otherDatabases?: number;
  updatedBy?: string;
  updatedAt?: string | null;
}

export interface QueryLogEvent {
  id: number;
  at: string | null;
  action:
    | 'sql_query_run' | 'sql_query_saved' | 'sql_query_deleted'
    | 'sql_database_added' | 'sql_database_changed' | 'sql_database_removed';
  who: string;
  query?: string | null;
  database?: string | null;
  sql?: string | null;
  /** Values by name for a run; the declared names for a saved or deleted query. */
  params: Record<string, string> | string[];
  outcome?: string | null;
  rows?: number | null;
  truncated: boolean;
  durationMs?: number | null;
  error?: string | null;
  /** Where a database is and the login Aurora uses, for an added, changed or removed one. */
  host?: string | null;
  port?: number | null;
  login?: string | null;
}

const API = '/api/sqlserver';

export const sqlserverService = {
  async getStatus(): Promise<SQLServerStatus> {
    const data = await apiRequest<SQLServerStatus>(`${API}/status`, { cache: 'no-store' });
    return { connected: Boolean(data?.connected), databases: data?.databases ?? [] };
  },

  async connect(payload: SQLServerConnectPayload): Promise<SQLServerStatus & { replaced?: boolean }> {
    return apiRequest(`${API}/connect`, {
      method: 'POST',
      body: JSON.stringify(payload),
      cache: 'no-store',
      timeout: 45_000,
      // A retry would sign in again with the same details: fail once instead.
      retries: 0,
    });
  },

  /** validatedAt is the registration the page showed: a newer one is not removed. */
  async remove(accountId: string, validatedAt?: string | null): Promise<SQLServerStatus> {
    const validated = validatedAt ? `&validated=${encodeURIComponent(validatedAt)}` : '';
    return apiRequest(`/api/connected-accounts/sqlserver?account=${encodeURIComponent(accountId)}${validated}`, {
      method: 'DELETE',
      cache: 'no-store',
      retries: 0,
    });
  },

  async listQueries(): Promise<ApprovedQuery[]> {
    const data = await apiRequest<{ queries: ApprovedQuery[] }>(`${API}/queries`, { cache: 'no-store' });
    return data?.queries ?? [];
  },

  async saveQuery(query: Omit<ApprovedQuery, 'id' | 'otherDatabases'> & { id?: number }): Promise<ApprovedQuery> {
    const data = await apiRequest<{ query: ApprovedQuery }>(`${API}/queries`, {
      method: 'POST',
      body: JSON.stringify(query),
      cache: 'no-store',
      timeout: 45_000,
      retries: 0,
    });
    return data.query;
  },

  async deleteQuery(id: number): Promise<void> {
    await apiRequest(`${API}/queries/${id}`, { method: 'DELETE', cache: 'no-store', retries: 0 });
  },

  async queryLog(): Promise<QueryLogEvent[]> {
    const data = await apiRequest<{ events: QueryLogEvent[] }>(`${API}/runs`, { cache: 'no-store' });
    return data?.events ?? [];
  },
};
