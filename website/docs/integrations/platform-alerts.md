---
sidebar_position: 7
---

# Platform Alerts: Google Cloud Monitoring, Oracle Cloud Monitoring, Vercel, Rootly

Aurora can take alerts straight from the platform your services run on, with no alerting tool in between. Each of these platforms sends its alerts to a webhook; Aurora opens an incident for each alert, folds related alerts into one incident, and starts a root cause analysis.

Receiving an alert and being able to look into it are two things, and each connector page shows both. The webhook only delivers alerts. To investigate one, Aurora reads from the platform: through the Google Cloud connector for Cloud Monitoring, the Oracle Cloud connector for Oracle Cloud Monitoring, and an optional access token for Vercel. In both cases Aurora only reads. Rootly manages incidents rather than running services, so there is nothing to read from it: Aurora investigates its incidents with your other connected tools.

## What Each Platform Does

| | Opens an incident | Kept as evidence, opens nothing | Resolves the incident |
|---|---|---|---|
| **Google Cloud Monitoring** | An alerting-policy incident opens | | Cloud Monitoring closes the incident. Aurora records the time Cloud Monitoring reports |
| **Oracle Cloud Monitoring** | An alarm fires (`OK_TO_FIRING`), or an Events rule sends an event | An event whose type ends in `.information` | The alarm returns to OK (`FIRING_TO_OK`) or is reset (`RESET`). Events have no end: someone resolves them in Aurora |
| **Vercel** | An alert triggers (`alerts.triggered`) | A deployment fails (`deployment.error`) | Someone resolves it in Aurora |
| **Rootly** | An incident is created (`incident.created`) | | The incident is resolved, closed, cancelled or deleted in Rootly |

Aurora resolves an incident only when the platform sends something that means the problem is over. Vercel sends no such event, so its incidents stay open until you resolve them in Aurora. Guessing would close incidents that are still happening.

An incident can hold several alerts: related ones are folded into it. It resolves when the last of its alerts from these platforms closes, so a folded alert that never closes keeps it open.

A failed Vercel build opens no incident: nothing was shipped, so what was running still is. The event is stored, and an investigation of a later alert can read it.

## How Requests Are Checked

A webhook URL alone is not a credential. Every request is checked before its body is read, and a request that fails is refused with `401`:

| Platform | Check |
|---|---|
| **Google Cloud Monitoring** | HTTP basic auth. The password is a secret Aurora creates when you connect. The channel's "token in the URL" option is not used, because URLs end up in access logs |
| **Oracle Cloud Monitoring** | HTTP basic auth, with a password Aurora creates when you connect. Oracle Notifications takes it as part of the subscription URL and sends it only when challenged, so a request without credentials gets a `401` that asks for them, and Oracle repeats it with them |
| **Vercel** | The `x-vercel-signature` header: an HMAC-SHA1 of the request body under the secret Vercel shows when you create the webhook. You paste that secret into Aurora |
| **Rootly** | The `X-Rootly-Signature` header: an HMAC-SHA256 of its timestamp and the request body under the secret Rootly shows when you create the webhook. You paste that secret into Aurora |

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

### Investigating a Cloud Monitoring alert

The alert says what fired: the policy, the condition, the value and the resource. To find out why, Aurora needs the **Google Cloud** connector, connected for the project the alerts come from. With it, the investigation reads that project's logs, metrics and resources, and the audit-log step searches that project instead of every accessible one.

Without it, alerts still open incidents, and the report says that the project's logs and resources could not be read. The Cloud Monitoring page shows **Can investigate in Google Cloud: No** and links to the Connectors page.

## Vercel

1. In Aurora, open **Connectors > Vercel** and copy the endpoint URL.
2. In Vercel, open your team's **Settings > Webhooks** and choose **Create Webhook**.
3. Select **Alerts Triggered**. **Deployment Error** is optional.
4. Choose the projects to watch, paste the endpoint URL, and create the webhook.
5. Vercel shows the webhook's secret once. Paste it into Aurora and choose **Save signing secret**. The page says **Waiting for the first alert**: Vercel has no test request, so it changes to **Connected** when Vercel's first signed request arrives. That is the first alert, which opens an incident as usual, or the first failed deployment if you selected **Deployment Error**, which opens none.

If you recreate the webhook in Vercel, choose **Replace signing secret** and paste the new one.

### Letting Aurora look inside Vercel (optional)

Alerts work with the signing secret alone. With a Vercel access token as well, an investigation reads the project's deployments, logs and metrics. The Vercel page shows the two apart: **Receiving alerts** and **Can investigate inside Vercel**.

1. In Vercel, open [Account Settings > Tokens](https://vercel.com/account/tokens) and create a token.
2. Under **Scope**, choose the team the alerts come from, or one project in it. Do not choose **Full Account**. Vercel has no read-only token, so the scope is what limits it.
3. In Aurora, on the Vercel page, paste the token and the team's slug or ID, and choose **Check and save token**. Aurora checks the token by listing projects before it stores it. A token Vercel does not accept is not stored.

Saving, replacing or removing the token does not touch the signing secret, and replacing the signing secret does not touch the token. **Disconnect** deletes both.

**What Aurora runs.** The agent uses the Vercel CLI, and Aurora runs only these commands, in every mode, whatever the token could do:

| Command | Reads |
|---|---|
| `vercel list` | Deployments |
| `vercel inspect` | One deployment, or its build log with `--logs` |
| `vercel logs` | Runtime logs, request records and function invocations |
| `vercel metrics` | Observability metrics and their schema |
| `vercel alerts`, `vercel alerts inspect` | Alert groups |

Every other command is refused before the token is read, as is any command that does not start with one of these words, including `vercel env`, `vercel api`, `vercel deploy` and `vercel alerts mute`, and so are the options that would send the token elsewhere or read another configuration (`--token`, `--api`, `--cwd`, `--global-config`, `--local-config`). The CLI gets the token from an environment variable, not from a `--token` argument.

**An investigation with a token** checks the deployments made just before the alert, then errors and logs, then the metric that fired. **Without a token** the alert still opens an incident; Aurora investigates with the alert, the repository and your other connected tools, and the report says that Vercel itself could not be checked.

**Plan limits.** What Vercel keeps limits what Aurora can read. Runtime logs are kept for 1 hour on Hobby, 1 day on Pro and 3 days on Enterprise, or 30 days with Observability Plus, and most metrics need Observability Plus. When something is not available on the plan, the report says so and the investigation carries on.

**Command policy.** If your organization uses a command allow list that was set up before this release, it has no rule for the Vercel commands, and the page says **blocked by the command policy**. An admin can choose **Allow Vercel read commands** there, or apply a policy template again in **Settings > Security**. New organizations and all three templates include the rule.

## Oracle Cloud Monitoring

Alarms and events reach Aurora through an Oracle Notifications topic with an HTTPS subscription.

1. In Aurora, open **Connectors > Oracle Cloud Monitoring** and choose **Create webhook URL and secret**. Aurora shows a subscription URL with a user name and password in it. Treat it as a secret.
2. In the Oracle Cloud console, open **Developer Services > Notifications** and create a topic, or open the one your alarms already use.
3. Choose **Create Subscription**, protocol **HTTPS (Custom URL)**, and paste the subscription URL.
4. Oracle sends a confirmation request. Aurora opens its confirmation link itself, after checking that the link points at Oracle Notifications, and the subscription turns from **Pending** to **Active** within a minute. The page in Aurora changes to **Connected**.
5. In **Observability & Management > Monitoring > Alarm Definitions**, edit each alarm that should open an incident: add the topic as a destination, with the message format **Raw** (Pretty JSON and the optimised format work too).
6. Optional: to investigate events, such as an Autonomous Database critical event, create a rule in **Events Service > Rules** whose action is **Notifications** with the topic. Route only events that need an investigation: each one opens an incident.

An alarm that keeps firing sends `REPEAT` messages; Aurora ignores them, since the first message already opened the incident. When the alarm returns to OK, the incident resolves. If the alarm fires again later, that opens a new incident.

### Investigating an Oracle Cloud alarm

An alarm names its metric namespace, its query, the values that broke the rule and the metric's dimensions. To find out why, Aurora needs the **Oracle Cloud** connector, connected for the tenancy the alarms come from: the investigation then reads the same metric around the time the alarm fired, and the resources and logs it points at. Without it, alarms still open incidents, and the report says that Oracle Cloud itself could not be read.

## Rootly

1. In Aurora, open **Connectors > Rootly** and copy the endpoint URL.
2. In Rootly, open **Settings > Webhooks** and choose **New Webhook**. Enter a name and paste the endpoint URL.
3. Select `incident.created`, `incident.resolved`, `incident.cancelled` and `incident.deleted`, and `incident.closed` if it is listed. With no event selected, Rootly sends all of them; Aurora ignores the ones it does not use.
4. Save the webhook. Rootly shows its signing secret once. Paste it into Aurora and choose **Save signing secret**. The page changes to **Connected** when the first event arrives; create an incident in Rootly to send one.

**Mitigated is not resolved.** `incident.mitigated` leaves the incident open in Aurora, because the cause may still be there.

**Reopening does not carry over.** Rootly sends no event of its own when an incident is reopened, so its incident in Aurora stays resolved.

**Private incidents never open in Aurora.** Everyone in your Aurora organization can read its incidents, and a private Rootly incident is limited to the people it names. If an incident is made private after it opened in Aurora, what Aurora already has stays. When it ends, Aurora takes only its ID and times, to resolve it.

**What is left out.** The fields that hold meeting links, email addresses and phone numbers are removed before Aurora stores an event. Text that people wrote, such as a title or a summary, is kept as written.

**Not live, not investigated.** Test, example, backfilled and scheduled (maintenance) incidents open nothing. If an incident becomes one of these after it opened in Aurora, it still resolves when it ends. An incident that is already over when it is created opens nothing either.

Aurora takes the incident as it was when it was created. Severity, services or a summary added in Rootly later do not reach Aurora. Rootly alerts (`alert.created`) open nothing: connect the tool that raises them.

## Replies in Slack

For Google Cloud Monitoring and Vercel: if the platform's own Slack app posts the alert in a channel Aurora is in, Aurora replies under that post when the investigation finishes. Turn this off per platform on its connector page, or for all platforms in the Slack settings.

## Rotating a Secret

For Google Cloud Monitoring and Oracle Cloud Monitoring, choose **Rotate secret** on the connector page. The old secret stops working immediately, so update it on the platform straight away: alerts are refused until you do. An Oracle subscription's URL cannot be edited: delete the subscription and create it again with the new URL. For Vercel, the secret is Vercel's; create a new webhook there and paste its secret. For Rootly, regenerate the secret on the webhook's edit form and paste the new one with **Replace signing secret**.

## Disconnecting

**Disconnect** deletes the stored secret, and for Vercel the access token as well. The webhook URL then refuses every request. Delete the webhook or notification channel on the platform as well, so it stops sending.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| The platform reports `401` | Wrong or missing secret. For Vercel and Rootly, the pasted secret belongs to a different webhook |
| The platform reports `503` | Aurora could not read its secret store or its queue. The platform retries, and a retried delivery is acted on once |
| The platform reports `413` | The body is over 1 MiB, which is not an alert |
| A Google Cloud test notification opens no incident | Expected: a test is not an incident |
| An Oracle subscription stays **Pending** | Aurora did not receive its confirmation request, or the request was refused. Check that the URL was pasted whole, then delete the subscription and create it again |
| An Oracle event incident never resolves | Expected: an event has no end. Resolve it in Aurora |
| Vercel: "Vercel did not accept this token" | The token is wrong or expired, or it is limited to a team and the team field is empty or names another team |
| A Vercel report says Vercel could not be checked | No access token is saved, or the command policy blocks the Vercel commands. The Vercel page says which |
| A Rootly incident did not open | It is private, or a test, example, backfilled or scheduled incident, or the webhook does not send `incident.created` |
| A Vercel incident never resolves | Expected: Vercel sends nothing when the alert ends. Resolve it in Aurora |
