// Alert sources that only send Aurora a webhook: no API credentials. Every
// delivery is checked against a secret, and a source is "connected" once one
// has passed that check; with a secret and no delivery yet it is "waiting".
// One setup page serves all of them; what differs is in this table.

export type WebhookAlertSourceId = 'gcpmonitoring' | 'ocimonitoring' | 'vercel' | 'rootly';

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
  docsLabel?: string;
  // For a platform that does not deliver to a "webhook" with a secret the user
  // updates in place: how it delivers, what the create button makes, and what
  // to do on the platform after a rotate or a disconnect.
  wording?: Partial<{
    delivers: string;
    create: string;
    intro: string;
    afterRotate: string;
    onDisconnect: string;
  }>;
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
    // For 'connector': which one, where it is connected, and what it needs access to.
    connector?: { name: string; href: string; scope: string };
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
      connector: { name: 'Google Cloud', href: '/gcp/auth', scope: 'the project named in the alerts' },
    },
  },
  ocimonitoring: {
    id: 'ocimonitoring',
    name: 'Oracle Cloud Monitoring',
    iconPath: '/oci.png',
    tagline: 'Investigate Oracle Cloud alarms and events as they fire',
    storageKey: 'isOciMonitoringConnected',
    stateEvent: 'ocimonitoringStateChanged',
    secret: 'minted',
    secretLabel: 'Password',
    steps: [
      'In the Oracle Cloud console, open Developer Services, then Notifications, and create a topic (or open the one your alarms use).',
      'Choose Create Subscription, protocol HTTPS (Custom URL), and paste in the subscription URL shown below. It carries the password, so treat it as a secret.',
      'Aurora confirms the subscription itself within a minute. Its status in Oracle changes from Pending to Active.',
      'Send alarms to the topic: in Observability & Management, open Monitoring, then Alarm Definitions, edit each alarm and choose the topic as its Notifications destination. Any message format works.',
      'Optional: to investigate events such as an Autonomous Database critical event, create an Events Service rule whose action is a notification to the topic.',
    ],
    waitingTitle: 'Waiting for the subscription',
    firstRequest:
      'Create the subscription in Oracle Cloud with the URL below. Its confirmation request connects Aurora. If the subscription stays Pending for more than a few minutes, check that the URL was pasted whole and the protocol is HTTPS (Custom URL), then delete it and create it again.',
    afterNewSecret:
      'Alarms are refused until the subscription uses the new URL. In Oracle Cloud, delete the subscription and create it again with the URL below.',
    rejected:
      'its password did not match. The subscription in Oracle Cloud uses an old URL: delete it and create it again with the URL below.',
    connectedNote: 'Only alarms and Events rules that send to this topic open incidents.',
    resolves:
      'Aurora resolves an alarm’s incident when the alarm returns to OK. An event has no end, so its incident stays open until someone resolves it in Aurora.',
    docsUrl: 'https://docs.oracle.com/iaas/Content/Notification/Tasks/create-subscription.htm',
    docsLabel: 'Oracle documentation: creating a subscription',
    wording: {
      delivers: 'Oracle Notifications delivers alarms and events from a topic to an HTTPS subscription.',
      create: 'Create subscription URL',
      intro: 'Start by creating the subscription URL. Aurora then shows it with the steps to follow. Nothing is connected until Oracle confirms the subscription.',
      afterRotate: 'Alarms are refused until the subscription uses the new URL: a subscription’s URL cannot be edited, so delete it in Notifications and create it again.',
      onDisconnect: 'Delete the HTTPS subscription on your topic in Notifications as well, so Oracle stops sending.',
    },
    investigation: {
      access: 'connector',
      where: 'inside Oracle Cloud',
      reads: 'the tenancy’s metrics, logs and resources',
      without:
        'Without it, alerts still open incidents, but the alert is all Aurora has from Oracle Cloud: it cannot read the tenancy’s metrics or resources, and the report says so.',
      connector: { name: 'Oracle Cloud', href: '/oci/onboarding', scope: 'the tenancy the alarms come from' },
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
  rootly: {
    id: 'rootly',
    name: 'Rootly',
    iconPath: '/rootly.svg',
    tagline: 'Investigate Rootly incidents as they are created',
    storageKey: 'isRootlyConnected',
    stateEvent: 'rootlyStateChanged',
    secret: 'pasted',
    secretLabel: 'Signing secret',
    steps: [
      'In Rootly, open Settings, then Webhooks, and choose New Webhook.',
      'Enter a name, and paste in the endpoint URL shown below.',
      'Select the events incident.created, incident.resolved, incident.cancelled and incident.deleted, and incident.closed if it is listed. With none selected, Rootly sends every event; Aurora ignores the others.',
      'Save the webhook. Rootly shows its signing secret once: copy it.',
      'Paste it below as the signing secret and save it.',
    ],
    waitingTitle: 'Waiting for the first event',
    firstRequest:
      'Aurora connects when the first event from Rootly arrives. To check it now, create or update an incident in Rootly. You can also leave this page: Aurora keeps listening.',
    afterNewSecret: 'Aurora connects again when the next event arrives.',
    rejected:
      'its signature did not match the signing secret saved here, so if it was a new incident, it was not opened in Aurora. Choose Replace signing secret and paste the webhook’s secret. If you no longer have it, regenerate it on the webhook’s edit form in Rootly.',
    connectedNote:
      'Private incidents never open in Aurora, because everyone in your organization can read incidents here.',
    resolves:
      'Aurora resolves the incident when it is resolved, closed, cancelled or deleted in Rootly. A mitigated incident stays open. Private, test, example, backfilled and scheduled incidents are ignored.',
    docsUrl: 'https://docs.rootly.com/configuration/webhooks',
    wording: { delivers: 'Rootly sends its incidents to a webhook.' },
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
  // The URL with the user name and password in it, for a platform whose form
  // takes no separate credentials (Oracle Notifications).
  subscriptionUrl?: string;
}

export interface CopyField {
  label: string;
  value: string;
  secret: boolean;
}

// The values the user copies into the platform, in the order its form asks for them.
export function copyFields(source: WebhookAlertSource, details: WebhookDetails): CopyField[] {
  if (details.subscriptionUrl) return [{ label: 'Subscription URL', value: details.subscriptionUrl, secret: true }];
  const fields: CopyField[] = [{ label: 'Endpoint URL', value: details.webhookUrl, secret: false }];
  if (details.username) fields.push({ label: 'User name', value: details.username, secret: false });
  if (details.webhookSecret) fields.push({ label: source.secretLabel, value: details.webhookSecret, secret: true });
  return fields;
}

// 'waiting': a secret is stored and no request has passed the check against it
// yet, so nothing shows that the platform is set up or that the secret is right.
export type ConnectionPhase = 'none' | 'waiting' | 'connected';

export function connectionPhase(status: { connected?: boolean; pending?: boolean } | null): ConnectionPhase {
  if (status?.connected) return 'connected';
  return status?.pending ? 'waiting' : 'none';
}
