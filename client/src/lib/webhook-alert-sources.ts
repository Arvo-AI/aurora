// Alert sources that only send Aurora a webhook: no API credentials. Every
// delivery is checked against a secret, and a source is "connected" once one
// has passed that check; with a secret and no delivery yet it is "waiting".
// One setup page serves all of them; what differs is in this table.

export type WebhookAlertSourceId = 'gcpmonitoring' | 'vercel' | 'railway';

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
  // While a secret is stored and no request has passed the check against it:
  // what the page is waiting for, and how to make the platform send it.
  waitingTitle: string;
  firstRequest: string;
  // The same, once a secret that was in use has been rotated or replaced.
  afterNewSecret: string;
  // What a request with the wrong secret means, and where to put it right.
  rejected: string;
  // What "Connected" does not cover: the part of the setup the first request cannot prove.
  connectedNote: string;
  // When an incident opened by this source is resolved, and by whom.
  resolves: string;
  docsUrl: string;
  // What an investigation reads from beyond the alert itself, and how it gets
  // access. 'token': an optional access token saved on this page. 'connector':
  // another connector, connected on the Connectors page.
  investigation?: {
    access: 'token' | 'connector';
    // Where the access reaches, as the page names it: "inside Vercel".
    where: string;
    // What Aurora reads once it has access.
    reads: string;
    // What an investigation is left with when it has none.
    without: string;
  };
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
      'Under Webhooks, choose Add new and paste in the endpoint URL shown below.',
      'Tick Use HTTP Basic Auth, and enter the user name and password below.',
      'Choose Test connection, then Save.',
      'Add the channel to each alerting policy that should open an incident in Aurora.',
    ],
    waitingTitle: 'Waiting for a test request',
    firstRequest:
      'Finish the steps below, then choose Test connection on the notification channel in Google Cloud.',
    afterNewSecret:
      'Alerts are refused until you update the password on the notification channel in Google Cloud. Then choose Test connection.',
    rejected: 'its password did not match. Check the password entered on the notification channel.',
    connectedNote: 'Only alerting policies that use this notification channel open incidents.',
    resolves:
      'Aurora resolves the incident when Cloud Monitoring closes it, and records the close time Cloud Monitoring reports.',
    docsUrl: 'https://cloud.google.com/monitoring/support/notification-options#webhooks',
    investigation: {
      access: 'connector',
      where: 'inside Google Cloud',
      reads: 'the project’s logs, metrics and resources',
      without:
        'Without it, alerts still open incidents, but the alert is all Aurora has from Google Cloud: it cannot read the project’s logs or resources, and the report says so.',
    },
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
      'Choose the projects to watch and paste in the endpoint URL shown below.',
      'Create the webhook. Vercel shows its secret once: copy it.',
      'Paste it below as the signing secret and save it.',
    ],
    waitingTitle: 'Waiting for the first alert',
    firstRequest:
      'Vercel has no test request, so Aurora connects when the first alert arrives, and opens an incident for it as usual. (A failed deployment connects it too, if you selected Deployment Error.) You can leave this page: Aurora keeps listening.',
    afterNewSecret: 'Aurora connects again when the next alert arrives.',
    rejected:
      'its signature did not match the signing secret saved here, so if it was an alert, it opened no incident. Choose Replace signing secret and paste the webhook’s secret. If you no longer have it, delete the webhook in Vercel and create a new one.',
    connectedNote: 'Only the projects selected on the Vercel webhook send alerts.',
    resolves:
      'Vercel sends nothing when an alert ends, so the incident stays open until someone resolves it in Aurora.',
    docsUrl: 'https://vercel.com/docs/webhooks',
    investigation: {
      access: 'token',
      where: 'inside Vercel',
      reads: 'the project’s deployments, logs and metrics',
      without:
        'Without a token, alerts still open incidents: Aurora investigates with the alert and your other connected tools, and the report says that Vercel itself was not checked.',
    },
  },
  railway: {
    id: 'railway',
    name: 'Railway',
    iconPath: '/railway.svg',
    tagline: 'Investigate crashed deployments and resource alerts',
    storageKey: 'isRailwayConnected',
    stateEvent: 'railwayStateChanged',
    secret: 'minted',
    secretLabel: 'Header value',
    steps: [
      'In Railway, open a project’s Settings, then Webhooks.',
      'Paste in the endpoint URL shown below.',
      'Add a custom header with the name and value below. Railway does not sign webhooks, so Aurora refuses a request without it.',
      'Select the deployment, monitor and volume events.',
      'Choose Test Webhook, then Save Webhook.',
      'Repeat for each project Aurora should watch: a Railway webhook belongs to one project, and the same URL and header work for all of them.',
    ],
    waitingTitle: 'Waiting for a test request',
    firstRequest:
      'Finish the steps below, then choose Test Webhook in Railway’s webhook form.',
    afterNewSecret:
      'Alerts are refused until you update the header value in Railway’s webhook form. Then choose Test Webhook.',
    rejected: 'its header value did not match. Check the custom header entered in Railway.',
    connectedNote: 'Only projects that have this webhook send alerts.',
    resolves:
      'A crashed deployment is resolved by the next successful deployment of the same service. Monitor and volume alerts stay open until someone resolves them in Aurora.',
    docsUrl: 'https://docs.railway.com/guides/webhooks',
  },
};

export type InvestigatedSource = WebhookAlertSource & {
  investigation: NonNullable<WebhookAlertSource['investigation']>;
};

export function investigates(source: WebhookAlertSource): source is InvestigatedSource {
  return source.investigation !== undefined;
}

export interface WebhookDetails {
  webhookUrl: string;
  webhookSecret?: string;
  username?: string;
  headerName?: string;
  headerValue?: string;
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
  if (details.headerName) fields.push({ label: 'Header name', value: details.headerName, secret: false });
  if (details.headerValue) {
    fields.push({ label: 'Header value', value: details.headerValue, secret: true });
  } else if (details.webhookSecret) {
    fields.push({ label: source.secretLabel, value: details.webhookSecret, secret: true });
  }
  return fields;
}

// 'waiting': a secret is stored and no request has passed the check against it
// yet, so nothing shows that the platform is set up or that the secret is right.
export type ConnectionPhase = 'none' | 'waiting' | 'connected';

export function connectionPhase(status: { connected?: boolean; pending?: boolean } | null): ConnectionPhase {
  if (status?.connected) return 'connected';
  return status?.pending ? 'waiting' : 'none';
}
