import { apiRequest } from '@/lib/services/api-client';
import type { WebhookAlertSourceId, WebhookDetails } from '@/lib/webhook-alert-sources';

export interface WebhookAlertSourceStatus {
  connected: boolean;
  // A secret is stored, and no request has passed the check against it yet.
  pending?: boolean;
  // While pending: when a request last failed the secret check.
  rejectedAt?: string;
  // When connected: when the first request passed the check against this secret.
  verifiedAt?: string;
  connectedAt?: string;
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

    async rotateSecret(): Promise<void> {
      await apiRequest(`${base}/webhook-secret/rotate`, { method: 'POST', cache: 'no-store' });
    },
  };
}
