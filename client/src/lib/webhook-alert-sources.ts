// Alert sources that only send Aurora a webhook: no API credentials, so
// "connected" means a secret exists that every delivery is checked against.
// One setup page serves all of them; what differs is in this table.

export type WebhookAlertSourceId = 'gcpmonitoring' | 'vercel';

export interface WebhookAlertSource {
  id: WebhookAlertSourceId;
  name: string;
  iconPath: string;
  tagline: string;
  storageKey: string;
  stateEvent: string;
  // 'minted': Aurora creates the secret and the user gives it to the platform.
  // 'pasted': the platform signs its requests and the user gives its secret to Aurora.
  secret: 'minted' | 'pasted';
  secretLabel: string;
  steps: string[];
  // When an incident opened by this source is resolved, and by whom.
  resolves: string;
  docsUrl: string;
}

export const WEBHOOK_ALERT_SOURCES: Record<WebhookAlertSourceId, WebhookAlertSource> = {
  gcpmonitoring: {
    id: 'gcpmonitoring',
    name: 'Google Cloud Monitoring',
    iconPath: '/google-cloud-svgrepo-com.svg',
    tagline: 'Investigate alerting-policy incidents as they open',
    storageKey: 'isGcpMonitoringConnected',
    stateEvent: 'gcpmonitoringStateChanged',
    secret: 'minted',
    secretLabel: 'Password',
    steps: [
      'In the Google Cloud console, open Monitoring, then Alerting, then Edit notification channels.',
      'Under Webhooks, choose Add new and paste the endpoint URL below.',
      'Tick Use HTTP Basic Auth, and enter the user name and password below.',
      'Choose Test connection, then Save.',
      'Add the channel to each alerting policy that should open an incident in Aurora.',
    ],
    resolves:
      'Aurora resolves the incident when Cloud Monitoring closes it, at the time Cloud Monitoring reports.',
    docsUrl: 'https://cloud.google.com/monitoring/support/notification-options#webhooks',
  },
  vercel: {
    id: 'vercel',
    name: 'Vercel',
    iconPath: '/vercel.svg',
    tagline: 'Investigate Vercel alerts as they trigger',
    storageKey: 'isVercelConnected',
    stateEvent: 'vercelStateChanged',
    secret: 'pasted',
    secretLabel: 'Signing secret',
    steps: [
      'In Vercel, open your team’s Settings, then Webhooks, and choose Create Webhook.',
      'Select the event Alerts Triggered. Deployment Error is optional: Aurora keeps it as evidence and opens no incident for it.',
      'Choose the projects to watch and paste the endpoint URL below.',
      'Create the webhook. Vercel shows its secret once: paste it here and choose Connect.',
    ],
    resolves:
      'Vercel sends nothing when an alert ends, so the incident stays open until someone resolves it in Aurora.',
    docsUrl: 'https://vercel.com/docs/webhooks',
  },
};

export interface WebhookDetails {
  webhookUrl: string;
  webhookSecret?: string;
  username?: string;
}

export interface CopyField {
  label: string;
  value: string;
  secret: boolean;
}

// The values the user copies into the platform, in the order its form asks for them.
export function copyFields(source: WebhookAlertSource, details: WebhookDetails): CopyField[] {
  const fields: CopyField[] = [{ label: 'Endpoint URL', value: details.webhookUrl, secret: false }];
  if (details.username) fields.push({ label: 'User name', value: details.username, secret: false });
  if (details.webhookSecret) fields.push({ label: source.secretLabel, value: details.webhookSecret, secret: true });
  return fields;
}
