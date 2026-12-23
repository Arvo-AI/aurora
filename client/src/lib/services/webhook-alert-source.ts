import { apiRequest } from '@/lib/services/api-client';
import type { WebhookAlertSourceId, WebhookDetails } from '@/lib/webhook-alert-sources';

// Receiving an alert and being able to look into it are two things. This is the
// second: whether an investigation can read from the platform itself.
export interface InvestigationState {
  ready: boolean;
  // What the saved token reaches, as the platform reported it when it was saved.
  team?: string | null;
  kind?: 'project' | 'account';
  project?: string;
  environment?: string;
  workspaces?: string[];
  // A token is saved, and the organization's command policy refuses the commands that use it.
  blockedByPolicy?: boolean;
}

export interface WebhookAlertSourceStatus {
  connected: boolean;
  // A secret is stored, and no request has passed the check against it yet.
  pending?: boolean;
  // While pending: when a request last failed the secret check.
  rejectedAt?: string;
  // When connected: when the first request passed the check against this secret.
  verifiedAt?: string;
  connectedAt?: string;
  // The admin whose access alerts are investigated with, while they are in the organization.
  connectedBy?: string | null;
  connectedByYou?: boolean;
  investigation?: InvestigationState;
}

export function webhookAlertSourceService(id: WebhookAlertSourceId) {
  const base = `/api/${id}`;
  return {
    async getStatus(): Promise<WebhookAlertSourceStatus | null> {
      try {
        return await apiRequest<WebhookAlertSourceStatus>(`${base}/status`, { cache: 'no-store' });
      } catch (err) {
        console.error(`[${id}] Failed to fetch status:`, err);
        return null;
      }
    },

    async connect(signingSecret?: string): Promise<WebhookAlertSourceStatus> {
      const raw = await apiRequest<WebhookAlertSourceStatus>(`${base}/connect`, {
        method: 'POST',
        body: JSON.stringify(signingSecret ? { signingSecret } : {}),
        cache: 'no-store',
      });
      return { connected: Boolean(raw?.connected), pending: Boolean(raw?.pending), connectedAt: raw?.connectedAt };
    },

    async getWebhookDetails(): Promise<WebhookDetails | null> {
      try {
        return await apiRequest<WebhookDetails>(`${base}/webhook-url`, { cache: 'no-store' });
      } catch (err) {
        console.error(`[${id}] Failed to fetch webhook details:`, err);
        return null;
      }
    },

    // The access token is checked with the platform before it is stored.
    async saveAccessToken(accessToken: string, team = ''): Promise<InvestigationState> {
      const raw = await apiRequest<{ investigation: InvestigationState }>(`${base}/access-token`, {
        method: 'POST',
        body: JSON.stringify({ accessToken, team: team || undefined }),
        cache: 'no-store',
      });
      return raw.investigation;
    },

    async removeAccessToken(): Promise<InvestigationState> {
      const raw = await apiRequest<{ investigation?: InvestigationState }>(`${base}/access-token`, {
        method: 'DELETE',
        cache: 'no-store',
      });
      return raw.investigation ?? { ready: false };
    },

    async rotateSecret(): Promise<void> {
      await apiRequest(`${base}/webhook-secret/rotate`, { method: 'POST', cache: 'no-store' });
    },
  };
}
