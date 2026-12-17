---
sidebar_position: 7
---

# Platform Alerts: Google Cloud Monitoring, Vercel, Railway

Aurora can take alerts straight from the platform your services run on, with no alerting tool in between. Each of these three platforms sends its alerts to a webhook; Aurora opens an incident for each alert, folds related alerts into one incident, and starts a root cause analysis.

Receiving an alert and being able to look into it are two things, and each connector page shows both. The webhook only delivers alerts. To investigate one, Aurora reads from the platform: through the Google Cloud connector for Cloud Monitoring, and with an optional access token for Vercel and for Railway. In every case Aurora only reads.

## What Each Platform Does

| | Opens an incident | Kept as evidence, opens nothing | Resolves the incident |
|---|---|---|---|
| **Google Cloud Monitoring** | An alerting-policy incident opens | | Cloud Monitoring closes the incident. Aurora records the time Cloud Monitoring reports |
| **Vercel** | An alert triggers (`alerts.triggered`) | A deployment fails (`deployment.error`) | Someone resolves it in Aurora |
| **Railway** | A deployment crashes or is killed for running out of memory; a monitor or volume alert triggers | A deployment fails to build or start; any event in a pull-request environment | A crashed deployment: the next successful deployment of the same service in the same environment. Monitor and volume alerts: someone resolves it in Aurora |

Aurora resolves an incident only when the platform sends something that means the problem is over. Vercel sends no such event, and Railway documents none for its monitor and volume alerts, so those incidents stay open until you resolve them in Aurora. Guessing would close incidents that are still happening.

An incident can hold several alerts: related ones are folded into it. It resolves when the last of its alerts from these platforms closes, so a folded alert that never closes keeps it open.

A failed build opens no incident on either platform: nothing was shipped, so what was running still is. The event is stored, and an investigation of a later alert can read it.

## How Requests Are Checked

A webhook URL alone is not a credential. Every request is checked before its body is read, and a request that fails is refused with `401`:

| Platform | Check |
|---|---|
| **Google Cloud Monitoring** | HTTP basic auth. The password is a secret Aurora creates when you connect. The channel's "token in the URL" option is not used, because URLs end up in access logs |
| **Vercel** | The `x-vercel-signature` header: an HMAC-SHA1 of the request body under the secret Vercel shows when you create the webhook. You paste that secret into Aurora |
| **Railway** | Railway does not sign webhooks, so you add a custom header, `Authorization: Bearer <secret>`, with a secret Aurora creates when you connect |

Secrets are stored in Vault. A delivery that is sent twice is acted on once. Bodies over 1 MiB are refused.

## Prerequisites

- An Aurora instance reachable from the internet (or a tunnel such as `cloudflared` for local development)
- A role in Aurora that can edit connectors
- **Vercel**: alerts need a Pro or Enterprise team, and most monitors need Observability Plus
- **Railway**: monitors need the Pro plan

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

## Railway

1. In Aurora, open **Connectors > Railway** and choose **Connect**. Aurora shows an endpoint URL and a header name and value, and the page says **Waiting for the first alert**.
2. In Railway, open a project's **Settings > Webhooks**.
3. Paste the endpoint URL and add the custom header.
4. Select the deployment, monitor and volume events.
5. Choose **Test Webhook**, then **Save Webhook**. Within a few seconds the page in Aurora changes to **Connected**. Railway does not document what its sample contains; if it describes a crashed deployment, Aurora opens an incident for it, which you can resolve in Aurora.

Railway webhooks belong to one project. Repeat steps 2 to 5 for each project Aurora should watch; the same URL and header work for all of them.

### Letting Aurora look inside Railway (optional)

Alerts work with the webhook alone. With a Railway access token as well, an investigation reads the service's deployments, logs and metrics. The Railway page shows this as **Can investigate inside Railway**.

Railway has no read-only token, so choose the narrowest one that covers your alerts:

| Token | Reaches | Create it in |
|---|---|---|
| **Project token** (preferred) | One environment of one project | The project's **Settings > Tokens** |
| **Workspace token** | Every project in the workspace | [Account Settings > Tokens](https://railway.com/account/tokens), with the workspace chosen |
| **Account token** | Everything your account can reach | The same page, with no workspace chosen. Not recommended |

In Aurora, on the Railway page, paste the token and choose **Check and save token**. Aurora asks Railway what kind of token it is and what it reaches, shows that on the page, and stores the token in Vault. It is never shown again. With a project token, alerts from other projects are investigated without it.

**What Aurora runs.** The agent uses the Railway CLI, and Aurora runs only these commands, in every mode, whatever the token could do:

| Command | Reads |
|---|---|
| `railway deployment list` | A service's deployments: status, time, commit |
| `railway logs` | Runtime, build, HTTP request, network and DNS logs |
| `railway metrics` | CPU, memory, network, disk and HTTP metrics |
| `railway status`, `railway service status` | The project, its services and their current deployments |
| `railway list`, `railway service list` | Projects, services |

Every other command is refused before the token is read, as is any option not listed for these. That includes `railway up`, `railway redeploy` and `railway down`; `railway variables`, `railway run`, `railway shell`, `railway connect` and `railway ssh`, which return secrets; `railway link` and `railway login`; `railway api`, which sends any GraphQL request; and `railway metrics --watch`. The CLI takes the token from its environment, not from an option of the command, and each command runs with a home and working directory of its own.

**An investigation with a token** checks the service's recent deployments, then the logs of the deployment that crashed, then its metrics. **Without a token** the alert still opens an incident, and the report says Railway itself was not checked.

**Plan limits.** Railway keeps logs for 3 days on Free, 7 days on Trial and Hobby, 30 days on Pro and up to 90 days on Enterprise.

**Command policy.** If your organization uses a command allow list that was set up before this release, it has no rule for the Railway commands. The Railway page says so, and an admin can add the rule there.

## Replies in Slack

For Google Cloud Monitoring and Vercel: if the platform's own Slack app posts the alert in a channel Aurora is in, Aurora replies under that post when the investigation finishes. Turn this off per platform on its connector page, or for all platforms in the Slack settings.

## Rotating a Secret

For Google Cloud Monitoring and Railway, choose **Rotate secret** on the connector page. The old secret stops working immediately, so update it on the platform straight away: alerts are refused until you do. For Vercel, the secret is Vercel's; create a new webhook there and paste its secret.

## Disconnecting

**Disconnect** deletes the stored secret, and for Vercel and Railway the access token as well. The webhook URL then refuses every request. Delete the webhook or notification channel on the platform as well, so it stops sending.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| The platform reports `401` | Wrong or missing secret. For Vercel, the pasted secret belongs to a different webhook |
| The platform reports `503` | Aurora could not read its secret store or its queue. The platform retries, and a retried delivery is acted on once |
| The platform reports `413` | The body is over 1 MiB, which is not an alert |
| A Google Cloud test notification opens no incident | Expected: a test is not an incident |
| Vercel: "Vercel did not accept this token" | The token is wrong or expired, or it is limited to a team and the team field is empty or names another team |
| A Vercel report says Vercel could not be checked | No access token is saved, or the command policy blocks the Vercel commands. The Vercel page says which |
| Railway: "Railway rejected this token" | The token was not copied whole, or has been deleted in Railway |
| A Railway report says Railway could not be checked | No access token is saved, the command policy blocks the Railway commands, or the saved project token belongs to another project than the alert. The Railway page shows what the token reaches |
| A Vercel or Railway monitor incident never resolves | Expected: Vercel sends nothing when an alert ends, and Railway documents no such event. Resolve it in Aurora |
| Railway stopped sending after a secret was rotated | Railway pauses a webhook for 24 hours after repeated failures. Update the header in Railway; deliveries resume when the pause ends |
| A Railway build failure opens no incident | Expected: only a crash of a running deployment does |
