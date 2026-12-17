---
sidebar_position: 7
---

# Platform Alerts: Google Cloud Monitoring, Vercel

Aurora can take alerts straight from the platform your services run on, with no alerting tool in between. Each of these platforms sends its alerts to a webhook; Aurora opens an incident for each alert, folds related alerts into one incident, and starts a root cause analysis.

These connections only receive alerts. Aurora holds no API credentials for the platform and cannot change anything there.

## What Each Platform Does

| | Opens an incident | Kept as evidence, opens nothing | Resolves the incident |
|---|---|---|---|
| **Google Cloud Monitoring** | An alerting-policy incident opens | | Cloud Monitoring closes the incident. Aurora records the time Cloud Monitoring reports |
| **Vercel** | An alert triggers (`alerts.triggered`) | A deployment fails (`deployment.error`) | Someone resolves it in Aurora |

Aurora resolves an incident only when the platform sends something that means the problem is over. Vercel sends no such event, so its incidents stay open until you resolve them in Aurora. Guessing would close incidents that are still happening.

An incident can hold several alerts: related ones are folded into it. It resolves when the last of its alerts from these platforms closes, so a folded alert that never closes keeps it open.

A failed Vercel build opens no incident: nothing was shipped, so what was running still is. The event is stored, and an investigation of a later alert can read it.

## How Requests Are Checked

A webhook URL alone is not a credential. Every request is checked before its body is read, and a request that fails is refused with `401`:

| Platform | Check |
|---|---|
| **Google Cloud Monitoring** | HTTP basic auth. The password is a secret Aurora creates when you connect. The channel's "token in the URL" option is not used, because URLs end up in access logs |
| **Vercel** | The `x-vercel-signature` header: an HMAC-SHA1 of the request body under the secret Vercel shows when you create the webhook. You paste that secret into Aurora |

Secrets are stored in Vault. A delivery that is sent twice is acted on once. Bodies over 1 MiB are refused.

## Prerequisites

- An Aurora instance reachable from the internet (or a tunnel such as `cloudflared` for local development)
- A role in Aurora that can edit connectors
- **Vercel**: alerts need a Pro or Enterprise team, and most monitors need Observability Plus

## Waiting and connected

A platform is **Connected**, on its page and in the Connectors list, once Aurora has received a request from it that passed the secret check. Until then it is waiting, and the Connectors list shows it under **Finish setup**: the secret is stored, but nothing shows yet that the platform was set up or that the secret is the right one. Alerts are accepted while waiting. A new secret has proved nothing, so rotating or replacing it puts the platform back to waiting until the next request.

If a request arrives while waiting and its secret is wrong, the page says so and gives the time. Check the value entered on the platform. **Cancel setup** deletes the secret.

## Google Cloud Monitoring

1. In Aurora, open **Connectors > Google Cloud Monitoring** and choose **Create webhook URL and secret**. Aurora shows an endpoint URL, a user name and a password, and the page says **Waiting for a test request**.
2. In the Google Cloud console, open **Monitoring > Alerting > Edit notification channels**.
3. Under **Webhooks**, choose **Add new**. Paste the endpoint URL, tick **Use HTTP Basic Auth**, and enter the user name and password.
4. Choose **Test connection**, then **Save**. Aurora accepts the test and opens no incident for it. Within a few seconds the page in Aurora changes to **Connected**.
5. Add the channel to each alerting policy that should open an incident in Aurora.

The alert names its project. If GCP is also connected, the investigation reads that project's resources, and the audit-log step searches that project instead of every accessible one.

## Vercel

1. In Aurora, open **Connectors > Vercel** and copy the endpoint URL.
2. In Vercel, open your team's **Settings > Webhooks** and choose **Create Webhook**.
3. Select **Alerts Triggered**. **Deployment Error** is optional.
4. Choose the projects to watch, paste the endpoint URL, and create the webhook.
5. Vercel shows the webhook's secret once. Paste it into Aurora and choose **Save signing secret**. The page says **Waiting for the first alert**: Vercel has no test request, so it changes to **Connected** when the first alert arrives. That alert opens an incident as usual.

If you recreate the webhook in Vercel, choose **Replace signing secret** and paste the new one.

## Replies in Slack

If the platform's own Slack app posts the alert in a channel Aurora is in, Aurora replies under that post when the investigation finishes. Turn this off per platform on its connector page, or for all platforms in the Slack settings.

## Rotating a Secret

For Google Cloud Monitoring, choose **Rotate secret** on the connector page. The old secret stops working immediately, so update it on the platform straight away: alerts are refused until you do. For Vercel, the secret is Vercel's; create a new webhook there and paste its secret.

## Disconnecting

**Disconnect** deletes the stored secret. The webhook URL then refuses every request. Delete the webhook or notification channel on the platform as well, so it stops sending.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| The platform reports `401` | Wrong or missing secret. For Vercel, the pasted secret belongs to a different webhook |
| The platform reports `503` | Aurora could not read its secret store or its queue. The platform retries, and a retried delivery is acted on once |
| The platform reports `413` | The body is over 1 MiB, which is not an alert |
| A Google Cloud test notification opens no incident | Expected: a test is not an incident |
| A Vercel incident never resolves | Expected: Vercel sends nothing when the alert ends. Resolve it in Aurora |
