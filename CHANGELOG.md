# Changelog

All notable changes to Aurora will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Alerts straight from Railway, on the same webhook pipeline as Google Cloud
  Monitoring, Oracle Cloud Monitoring and Vercel. Railway does not sign its
  webhooks, so every request must carry a secret header Aurora creates at
  connect. A deployment that crashes or runs out of memory opens an incident,
  and the next successful deployment of the same service in the same
  environment resolves it; a failed build is kept as evidence and opens
  nothing. A monitor or volume alert opens an incident and its "resolved"
  event resolves it. Events from pull-request environments, and the sample
  Railway's Test Webhook button sends, open nothing.
  An optional token (a project token, or a workspace or account token) lets an
  investigation read the service's deployments, logs (runtime, build, HTTP)
  and metrics from Railway's API, with four read-only tools
  (`railway_list_deployments`, `railway_get_logs`, `railway_get_metrics`,
  `railway_get_project`). Aurora sends only a fixed set of read queries:
  nothing that deploys or changes a service, and nothing that reads
  variables. A monitor's checks can call these tools too, except the logs
  one. See `website/docs/integrations/platform-alerts.md`.

### Changed
- Google Cloud Monitoring, Oracle Cloud Monitoring, Vercel and Railway alerts
  are investigated as the admin who connected the source or last changed its
  secret, not the member the webhook URL names, and only admins can connect
  these sources, see their secret, rotate it or disconnect them: whoever
  holds the secret can send alerts. Their setup pages name the admin whose
  access alerts are investigated with, and show other members what is
  happening instead of the setup steps. When that admin moves to another
  organization, the connection stays and passes to a member who remains.
- Automatic monitors (`AUTO_MONITORS_ENABLED`, on by default, with
  `MONITORING_VERSION=actions`). After each infrastructure discovery, Aurora
  compares what is running with the monitors and alerts that exist and makes a
  monitor for each system nothing watches: 10 at most per run, what customers
  use first, then security, then internal tools. Aurora then studies each
  system in depth and makes a monitor for each of its parts (services, data
  stores, scheduled jobs, what people do with it; 10 at most per system), each
  with its own checks. Together these use at most half of
  `MONITOR_CHECKS_MAX_PER_ORG`. Monitors of one system share an open incident:
  a second one that finds a problem adds to it and starts no second
  investigation. It skips a system that a
  working alert already covers and one that did no real work in the last 7
  days; a scheduled job that should have run and did not is not idle, and a
  system of the same name in a second account gets its own monitor. The monitors belong to an admin,
  but every run of theirs, and their checks, read only what an admin left open to
  Aurora on the Access tab, never with that admin's own access. They cannot read
  other people's chats, change org memory or use a laptop nobody shared. Asking Aurora to watch for things
  breaking without naming a service ("tell me when my services go down")
  starts the same run, from chat, Slack, a text or the CLI, and Aurora no
  longer asks which service; the result comes back where they asked. A run a
  person asks for reads only the connectors that person may use. An account
  that could not be read is posted once in the Slack incidents channel. The Monitoring page marks these monitors
  **By Aurora** and shows why each was made. When a service is missing from
  two discoveries 20 hours or more apart, the channel is asked once whether to delete
  its monitor and those of its parts (**Delete** or **Keep**); a monitor a
  person deleted is not made again. Deleting a system's monitor deletes those
  of its parts. **Posts about monitors Aurora sets up by itself**, on the Slack page,
  turns the posts and the question off. These runs only make monitors: they
  never change, mute or delete one.
  `python -m services.actions.auto_monitors_reset`, run in the server container
  with the switch off, removes what the feature made after showing it and asking for a yes. The
  incidents of a monitor that was already deleted stay.

### Security
- The run that makes automatic monitors has no terminal and no SSH tool
  (`terminal_exec`, `tailscale_ssh`). It reads through `cloud_exec` and the
  connectors' read tools.
- A monitor's saved study is written only by that monitor's own study run. A
  chat, the Artifacts page and the MCP tools can read it, and can no longer
  change, rename, replace or delete it.
- Continuing an unfinished investigation that ran with Aurora's access runs
  with Aurora's access again, not with that of the incident's owner.

## [1.5.42] - 2026-12-31

### Added
- When something serious breaks (production down, customers affected, or a
  serious security hole), Aurora works out who most likely looks after it and
  tells that person at once, by text, or by Slack direct message when they have
  no confirmed number. They get one reminder if a text goes unanswered, and the
  cause once it is found. On by default, for organizations that already exist
  too: an admin turns it off with **Tell someone right away**, on the Text
  Messages card in the Connectors page or in Settings.
- Personal memory: each person has notes of their own beside the organization's
  memory, on the Activity page's Memory tab. Aurora uses them only in chats that
  person starts, and removing the person deletes them.
- SCIM 2.0 provisioning (`/scim/v2/Users`): an identity provider such as
  Microsoft Entra ID can create members and remove them. Off until an admin
  creates a token under Settings, Organization, SSO.
- Alert investigations send fewer tokens, behind three settings that are on by
  default: `RCA_TRIMS`, `RCA_GRAPH_CONTEXT` and `RCA_UNDER_PRICE_STEP`. Set one
  to `false` to turn it off.
- `BEDROCK_MAX_OUTPUT_TOKENS` (32000): the output limit sent to Bedrock with
  every call. Without one, Bedrock cut each reply at 4096 tokens.
- `BEDROCK_MODEL_EFFORT` (empty): how hard a model on Bedrock thinks when it
  does the agent's own work, for example `anthropic/claude-haiku-5.5=max`.
  Empty keeps each model's default, so nothing changes until it is set.
- Slack: when a follow-up changes an RCA's root cause or fix, a short update is
  posted where the first RCA went, and the pin moves to it.
- Alerts Aurora manages (`MONITORING_VERSION=actions`). Ask for one in chat,
  Slack, a text, the API or MCP, and Aurora makes a monitor for that service.
  Editors and admins can also change, mute (7 days at most), acknowledge or
  close alerts from web chat or by text, Aurora's own and those in Datadog and
  PagerDuty; each change shows what it will do and waits for a yes. Changing
  Datadog alerts needs two more permissions on its application key:
  `monitors_downtime` and `monitors_write`. Where Aurora tells the most likely
  person about an alert, a Datadog recovery also resolves its incident.
- Redis connector, for Redis and Valkey wherever they run (Amazon ElastiCache
  and MemoryDB, Azure Cache for Redis, Azure Managed Redis, self-hosted). Add
  instances by host and port and sign in with a password (and optional user
  name) or, on Azure, a Microsoft Entra app registration. Aurora reads server
  health, memory, replication and cluster state, the slow log, client
  connections and key names with their type, size and TTL. Besides signing
  in, it sends only commands from a fixed read-only list, and never reads a
  key's value. To learn whether a login could write, it queues a few writes
  inside `MULTI` and discards them: none is executed. The page shows the
  result and gives the ACL rule for a read-only user. Each instance is its own access scope and can be granted
  to a team.
- AWS read-only role: `elasticache:Describe*`/`List*` and
  `memorydb:Describe*`/`List*`, so Aurora can find an instance's endpoint.
- Use all of Aurora from a text message, an MCP client, plain HTTP or the CLI,
  with the role you have in the web app. MCP's `search_tools` also finds the web
  app's routes and `call_tool` runs them; `read_tool` does the same for reads
  only. The same token works over HTTP at `/v1`, and in the new `aurora ask` and
  `aurora api` commands. A change asked for by text is not made at once: Aurora
  texts back exactly what it will run and runs it once on a YES within 10
  minutes, or on the exact name for something that deletes. What only
  an admin may change (members, roles, teams, connector access, the command
  policy, organization settings, single sign-on) and making tokens stay in the
  web app, and a step that carries a secret is refused over MCP and text.

### Fixed
- Texting Aurora: a question by text is answered as in the web chat. It used to
  run with the prompt of an alert investigation, which looked for an incident
  and a root cause whatever was asked. The new instructions for texts: read
  short and casual texts in the light of the conversation, look things up
  instead of asking, say first what a text cannot do, and state only what was
  checked.
- Texting Aurora: several texts in a row get one answer, and so does everything
  that waited while Aurora was working. The first text that has to wait is told
  so. A conversation lasts until two hours pass without a text, as in a Slack
  DM (was 30 minutes).
- Texting Aurora: a text conversation works like one in Slack. The answer is
  sent as soon as it is written, and a question that takes longer than 45
  seconds gets one "Still looking into it." (with typing dots in iMessage).
  Aurora knows who is texting, uses their personal memory and saves to it when
  asked, and takes the question after an alert text to be about that alert.
- Texting Aurora: answers keep their line breaks and are no longer cut at 480
  characters, or on the number of the next list item. The limit is 1,600, and
  an answer that is cut links to its chat. Names like `orders_db` and
  comparisons like `p95 > 200` arrive as written, in incident texts too.
- Texting Aurora: a run that ends without an answer says so. It used to send
  the answer to the previous question again.
- Slack: questions asked quickly one after another about the same RCA are
  answered in turn. One whose worker stops is picked up again, and a question
  that fails leaves the report as it was.
- A saved conversation is always built from the chat's own messages.

## [1.5.41] - 2026-12-26

### Added
- SQL Server connector. Add databases by host, port, database and login; the
  connection is checked before it is saved and the password is kept in the
  secrets backend. Each database has a timeout and a row limit. Aurora runs
  only queries an admin has approved, by name, with parameter values bound
  through `sp_executesql`: no tool takes SQL text, and a query must compile
  before it is saved. Every run is written to the audit log (who, SQL,
  parameters, database, outcome, duration, rows) and admins see it in a
  query log on the page. Each database is its own access scope and can be
  granted to a team. The server image now includes Microsoft's ODBC Driver 18.
- Monitor checks (`MONITORING_VERSION=actions`). After a monitor has studied
  what it watches, its run saves up to 25 checks: read-only commands and read
  tool calls, each with the answer it gives while healthy. Aurora runs them
  every 15 minutes with no model, and a check that gives a wrong answer
  starts the monitor's run early. While the monitor has an incident open, a
  check that reads healthy again starts one more run, so its OK can close the
  incident. A monitor that runs every 15 minutes or more often gets no
  checks. A monitor's row lists its checks and says why its latest run
  started early. On by default: `MONITOR_CHECKS_ENABLED=false` turns it off,
  and monitors then run on their schedule only. `MONITOR_CHECKS_MAX` (25,
  from 1 to 50) is the most checks one monitor may have, and
  `MONITOR_CHECKS_MAX_PER_ORG` (1000) the most across an organization's
  monitors.
- incident.io: Aurora can read what responders said on an incident's calls.
  A new read-only tool reads the transcripts incident.io's Scribe captured,
  oldest call first, and reads a long call in parts. The API key needs the
  permission to view call sessions and their transcripts, listed as optional
  on the connect page; without it Aurora says which permission to add.

### Changed
- MCP tokens: only admins create them (before, editors could too). An admin
  makes a token for themselves or for a member who is not an admin, and a
  token made for a member acts as that member. A new token needs a note
  saying what it is for and a lifetime: 30 days, 90 days (the default), a
  year, or no expiry. Tokens can be rotated, and admins can change a token's
  expiry. Members still see, rotate and revoke the tokens they hold, and
  existing tokens keep working. Admins see every tool call and resource read
  a token makes under Activity → MCP Tokens: what ran, the outcome and how
  long it took, never arguments or results. Each token can make up to 120
  calls a minute and 5,000 a day. A revoked or rotated secret is refused from
  the next call; before, it could take up to 60 seconds.
- Activity → History, the audit log and the agent's audit tools name Aurora,
  not a person, for runs nobody asked for: alert investigations, scheduled
  and incident-triggered actions, pull request risk reviews. The account
  whose access such a run used is shown next to it, and "Aurora" can be
  picked in the user filter. The current investigation
  of each existing alert incident is updated too, and so are past action runs
  that recorded what started them.
- Runs Aurora starts itself have their own connector access. By default they
  can use every connected connector, whatever is limited for everyone or for
  the team of the person whose account the run uses. Admins can limit them in
  Organization → Access, under "Aurora". Runs a person asks for still use that
  person's access. Actions, monitors and monitor questions keep the access of
  the account they run on, since a person writes what they do.
- When Aurora looks into something said in a Slack channel without being
  mentioned, it uses only the connectors any viewer in the organization can
  use, since its answer can be read by everyone in the channel. An incident
  it opens from there is investigated with the same access, also when someone
  continues that investigation, and so is the run that tells the right team.

### Fixed
- A new monitor gets its checks again on Claude models that refuse a changed
  conversation ("The block is bound to a different conversation"). Aurora no
  longer sends Claude's signed thinking back when it continues a chat, so a
  follow-up message cannot fail this way either.
- The same error can no longer end an investigation part-way: when a related
  alert arrives while it runs, when it is long enough that old messages are
  dropped, or when a model has to be asked in words to call a tool. A related
  alert also stays in view for the rest of the investigation. Before, the model
  was shown it once.

### Security
- An incident's run data (the agent's steps and tool output, the timeline and
  the RCA findings) is read only from the incident's own organization.
  Before, on an install with more than one organization, a signed-in user
  who knew another organization's incident id could read it. Metrics queries
  are scoped to the caller's organization.
- Sign-in callbacks for Google Cloud, Slack and PagerDuty use a random
  one-time state, kept per provider.
- Approving a CloudWatch SNS topic needs the webhook URL Aurora issued. A
  topic approved earlier keeps delivering to its older address.
- Secrets cached in Redis are encrypted.
- Azure discovery logs in to a folder of its own, and the login secret is no
  longer on the command line.
- Aurora's own tokens and bearer tokens are masked in command output.
- Command rules and Ask mode are stricter about what one command may
  contain, and Ask mode refuses options that change a command's endpoint or
  identity.
- The local exemption from rate limiting looks at the connection, not at a
  header.
- Directory, file and ssh arguments are quoted in shell commands.
- Bump `semver` to 7.8.6 and 6.3.2, and `parse5` to 8.1.1.

## [1.5.40] - 2026-12-21

### Upgrade notes
- **Slack: add the `usergroups:read` bot scope and reinstall the Slack app.**
  A monitor's incident can mention the Slack group the Slack memory names
  (for example `@dba-team`), and listing groups needs this scope. Until it
  is added, groups are not mentioned and everything else works.

### Added
- Monitors tell people about what they find. When the investigation ends,
  the routing run posts the cause in the team's channel, or in the incidents
  channel when no team channel fits, and mentions the people or the Slack
  group the Slack memory says should be told. It never uses @channel, @here
  or @everyone. An incident a monitor opened is shown as coming from a
  monitor, not from a chat.
- The person who set up a monitor chooses which Slack direct messages they
  get: none, the cause when it is known, or also a message as soon as the
  monitor finds a problem. A later continuation of the investigation sends
  them "the RCA was updated". The choice is made when creating the monitor
  and can be changed on its row.
- "When a monitor finds a problem" on the Slack manage page posts in the
  incidents channel as soon as a monitor finds a problem, naming the monitor
  and who set it up. Off by default.
- Slack replies Aurora posts on its own can tag a person or a Slack group
  when the Slack memory says to, or when someone in the thread owns the
  problem. @here, @channel and @everyone are still removed.
- Admins (and editors, where the org lets them read other people's chats) can
  share any chat, not only their own.
- Settings → Organization → Access → **Share chats by default**: on unless an
  admin turns it off. New chats are created with their share link. Chats made
  before this release have no link until someone turns sharing on.

### Changed
- Monitor runs no longer post "Action Started" / "Action Complete" cards,
  except a run that fails.

### Fixed
- A message the input guardrail blocks now gets a reply ("Your message was
  blocked by our safety system…") in the web chat, Slack, Google Chat and
  Teams, and the reply is saved with the chat. The web chat used to end the
  turn with no answer, and Slack answered "Sorry — I hit an error". A blocked
  action or monitor run is now marked as an error instead of a success.
- When memory editing is refused, the agent says which role was refused and
  which Access-tab switch allows it, instead of calling it a workspace-wide
  setting. The memory page, the memory collector and the chat use one rule
  for who may edit memory.

## [1.5.39] - 2026-12-21

### Added
- Custom MCP servers can sign each user in with Microsoft Entra (`entra`
  auth type). The server keeps only the Entra app settings; each user links
  their own Microsoft account once, and every chat calls the server with that
  user's own access token, so a server that authorizes by Entra roles sees
  the real user.
- `MCP_MAX_SERVERS` sets the per-organization cap on custom MCP servers
  (default 10, the previous fixed value).
- Activity → History: a chat's transcript has an **Open chat** link for its
  owner, so a past chat can be continued.
- Oracle Cloud (OCI) connector. Connect one tenancy per organization with an
  API signing key on an IAM user you create for Aurora; paste the
  configuration preview Oracle shows after adding the key to fill the form.
  Aurora checks the key's fingerprint, stores the key in Vault and never
  stores the passphrase. The agent can read OKE clusters and node pools,
  compute, Autonomous Database state and metrics, load balancers, networking,
  storage metadata, Monitoring, Logging search and Audit events, and the
  state of Oracle Integration, GoldenGate, Connector Hub and Full Stack
  Disaster Recovery, in every subscribed region. It is read-only in every mode: Aurora refuses `oci`
  commands that create, change or delete anything, return credentials, or
  switch identity or endpoint, whatever the IAM policy allows. It reads a
  fixed list of 46 services, and removes secret values (a CHAP secret, a BGP
  key, function configuration, instance metadata) from the results of the
  reads it runs. When an admin connects,
  Aurora adds a read-only `oci` allow rule to Settings → Security; anyone else
  is told an admin has to add it. Pods on OKE are reached
  through the kubectl agent. The setup guide gives a narrow IAM policy, a
  broad one, and a compartment-scoped variant.
- Alerts from Oracle Cloud Monitoring. An Oracle Notifications topic sends
  alarms and Events rule events to Aurora over an HTTPS subscription whose URL
  carries a password; Aurora asks for it with a basic-auth challenge, as
  Oracle requires, and confirms the subscription itself after checking that
  the confirmation link is Oracle's. A firing alarm opens an incident and an
  investigation, which reads the tenancy through the Oracle Cloud connector;
  the incident resolves when the alarm returns to OK or is reset, and the
  alarm's next firing opens a new one. Events open incidents that stay open
  until resolved in Aurora; informational events are kept for investigations.
- Alerts straight from Google Cloud Monitoring and Vercel. Each sends its
  alerts to a webhook; Aurora opens an incident, folds related alerts into it
  and starts an investigation. Every request is checked before it is read: a
  basic-auth password for Cloud Monitoring, the request signature for Vercel.
  A platform shows as connected only after its first request has passed that
  check; until then its page says it is waiting and the Connectors list shows
  it under "Finish setup". A request with the wrong secret is reported on the
  page while it waits, and a rotated or replaced secret waits again.
  Cloud Monitoring incidents resolve when the alert closes. Vercel alerts stay
  open until resolved in Aurora, because Vercel sends nothing when one ends.
  When the platform's own Slack app posts the alert in a channel Aurora is
  in, the finished RCA is posted as a reply under it; each connector page has
  a switch for this. A Cloud Monitoring close runs the org's "on incident
  resolved" actions.
  Each page also says, apart from whether alerts arrive, whether Aurora can
  investigate them. For Vercel that is an optional access token: with one, an
  investigation reads the project's deployments, logs and metrics through the
  Vercel CLI (`cloud_exec` provider `vercel`). Aurora runs only `list`,
  `inspect`, `logs`, `metrics` and `alerts` (list and inspect), in every mode,
  and refuses every other `vercel` command before the token is read. Without a
  token the alert still opens an incident and the report says Vercel was not
  checked. For Cloud Monitoring the page says when the Google Cloud connector
  is not connected, since that is what reads the project's logs.
  The server image now ships Node.js 22 (was 20) and the Vercel CLI 69.4.0.
  An organization whose command allow list predates this release has no rule
  for the Vercel commands: the Vercel page says so and an admin can add the
  rule there.
  See `website/docs/integrations/platform-alerts.md`.
- GCP: investigations read the Admin Activity audit log before other GCP
  reads. The GCP investigation guidance gives the agent the command and tells
  it that the change behind an incident can be hours or days older than the
  alert, and to confirm or rule out a change that precedes it.

### Fixed
- incident.io: the RCA and the "investigating" notice go to the incident's
  Slack channel again. Until it has opened the channel, incident.io sends
  `not_created_yet` as the channel id; Aurora stored it as the channel and
  then ignored the update that named the real one. Only a real Slack channel
  id is now accepted.
- A `grep` pattern after a pipe in a kubectl agent command is refused when its
  repeat counts (`{n}`) would take gigabytes of memory to compile.
- Investigations: a command whose whole output was a bare number or string
  (for example `0`) ended the investigation with an error while its messages
  were being consolidated.
- Alert correlation (every alert source, with recurrence detection `off` or
  `shadow`): an alert is no longer attached to an incident that was resolved
  or merged between being matched and being attached. It was left on a
  closed incident with no investigation; it now opens its own.
- An alert whose title is longer than about 250 characters now gets its
  investigation. The chat session title is a 255-character column, the
  title was written to it uncut, and the insert failed on every attempt, so
  the alert was retried and then dropped. The session title is now cut to
  fit and ends in "…"; the incident keeps the full title. Chat titles set
  through the API are cut the same way, and Netdata alert names of any
  length are stored.
- A report written for an incident that is already resolved no longer tells
  the reader to acknowledge or resolve it. The report writer and the
  next-step recommender are now told the incident is resolved and when, and
  write follow-ups (the durable fix, prevention, checks that the fix held)
  in place of steps to restore service. The next steps are also what goes
  out in the PagerDuty note.
- PagerDuty: a resolve now records when the incident was resolved, so it
  counts towards MTTR; a repeated resolve keeps the first time. An
  acknowledge no longer puts an analyzed incident back to "investigating".
  A resolved incident reopens, and loses its resolved time, when PagerDuty
  sends an event that happened after the resolve: a reopen, the acknowledge
  after one, or a new trigger. An event from before the resolve that arrives
  late or twice changes nothing, so a repeated trigger no longer reopens a
  resolved incident and investigates it again, and a repeated resolve from
  before a reopen no longer closes the reopened incident. Aurora now accepts
  `incident.reopened`; add it to the webhook's events in PagerDuty.
- The incident page shows "Resolved <time>" beside the report when the
  incident has a resolved time, and says so when the incident was resolved
  after the report was written. The report
  text itself is not rewritten. Reports written before this release carry
  no report time and get the resolved time only.
- Ask mode on GCP: Cloud Run reads run (`gcloud run services list`,
  `describe`, `revisions list`, `jobs executions list`, `services logs
  read`). `run` is a write verb to the read-only check, and it took the
  Cloud Run command group for one, so every Cloud Run read was refused.
  Deploys, updates, deletes, `jobs execute`, `services proxy` and `logs
  tail` stay refused, and so does an option placed before the operation.
  Scheduled checks get the same reads.
- Ask mode: release history reads run. `gcloud deploy` (Cloud Deploy
  `releases`, `rollouts`, `targets`, `delivery-pipelines` list and describe),
  `aws deploy list-*` and `get-*` (CodeDeploy), and `kubectl rollout history`
  and `rollout status` were refused because `deploy` and `rollout` are write
  verbs to the read-only check. Promoting, approving, creating, stopping,
  `rollout undo`, `restart`, `pause` and `resume` stay refused.
- `bq` works in terminal pods. The pod runs the server image, whose
  `PYTHONPATH=/app` put Aurora's `utils` package ahead of the one `bq`
  ships, and every `bq` command that reached the API failed on import.
- Ask mode on GCP: `gcloud storage ls`, `cat` and `du`, and `gsutil cat`,
  `du` and `stat`, are reads. The Observability Only and Standard
  Operations policy templates gain a `gcloud storage` read rule beside the
  `gsutil` one, and orgs that already hold the template's `gsutil` rule
  receive it once at start-up, with the same enabled state and scope.
  `cat` returns whatever the object holds.

## [1.5.38] - 2026-12-15

### Fixed
- Team routing runs again for orgs with a few weeks of incidents. The input
  safety check refused any text over about 13,400 characters (16,000 with its
  own instructions), and the Incident Index routing reads is up to 40,000, so
  every routing run ended without posting. The check now takes about 57,000
  (60,000 with its instructions). Chat messages over the old limit were
  refused the same way and now go through.

## [1.5.37] - 2026-12-15

### Changed
- incident.io: when an incident has its own Slack channel and Aurora is in it,
  the RCA is posted there as a reply under the post incident.io opened the
  channel with, and pinned. Aurora looks in that channel only and no longer
  gives up three minutes after the webhook. Inviting Aurora to the channel
  later posts the RCA then, and so does a later incident.io webhook of the
  incident that names its channel. Pinning needs the new `pins:write` bot scope: add
  it to your Slack app and reinstall it, otherwise the RCA is posted without a
  pin.

- Activity → History is open to every member. Those who may audit the org's
  chats (admins, and editors when the org allows) still see every chat;
  everyone else sees only their own.
- The chat server refuses a message when it can't check whose chat it is,
  instead of letting it through.

### Added
- Share a chat by link. The chat's owner turns on **Share by link** in the
  chat header, or in the Sharing panel when opening the chat in Activity →
  History. The link opens a read-only copy with recognised secrets redacted;
  new messages show up on the next load. Signed-in members of the org can
  open it. Turning the link off revokes it, and turning it on again makes a
  new one.
- **Public chat links** (Settings → Access, off by default): when an admin
  turns it on, a shared chat's link opens for anyone, signed in or not.
- Dynamic alerting: a line in the Slack memory can set the level for every
  public channel whose name starts a given way, as `- #inc-*: free` under
  `## Dynamic alerting`. Use it for channels that are created as needed, such
  as incident channels. A line with a channel's full name still wins, and a
  private channel is still read only if a line has its own name.
- Dynamic alerting: Settings lists every channel Aurora is in with the level
  that applies there, and marks the private ones.
- Slack settings: **Reply in thread** (on by default). Off: the RCA is its own
  message in the channel instead of a thread reply.
- Slack settings: **Announce investigations in the incident channel** (off by
  default). On: Aurora posts in an incident.io incident's own channel when it
  starts investigating.
- Slack settings: **Pin the RCA in the incident channel** (on by default).
  Off: the RCA in an incident.io incident's own channel is not pinned.

### Security
- `dnspython` 2.9.0 → 2.9.2 (GHSA-vvf4-9x63-8xvv).

### Changed
- Replies Aurora posts in Slack on its own (the `sure` and `free` dynamic
  alerting levels) keep tags of people and user groups, so a reply can notify
  the owner or on-call group it is about. Before, every tag was removed.
  `@here`, `@channel` and `@everyone` are still removed from these replies.

## [1.5.36] - 2026-12-11

### Added
- Monitors are now scheduled Actions. On the Monitoring page, Create monitor
  takes one sentence saying what to watch and how often to run it ("Run
  every": 1 hour by default, 5 minutes at least). Each run is a read-only
  agent run that ends with a verdict, OK, PROBLEM or UNSURE, and one sentence;
  the list shows the latest. Runs use `MONITOR_MODEL` (unset: the Haiku model
  on Anthropic, Bedrock and OpenRouter).
- A monitor studies what it watches on its first run: what it is for, where
  it lives, what normal looks like and what would count as broken. The study
  is saved in memory and every later run starts from it. It runs on the main
  model, and is done again when the monitor's instructions change.
- A monitor's PROBLEM opens an incident and starts an investigation, the way
  an alert does. While that incident is open, a later PROBLEM is added to it
  instead of opening another, and an OK closes it without a person. An OK
  leaves the incident open when an alert has been attached to it in the
  meantime. UNSURE changes nothing. Later runs are told what the monitor
  raised before and what each investigation found.

### Changed
- `MONITORING_VERSION` (Helm: `config.MONITORING_VERSION`) chooses which
  Monitoring an install runs, and the default is the new one, `actions`. After
  an upgrade the Monitoring page lists the new monitors only. Checks and
  standing questions saved before keep running in the background: they are on
  no page, cannot be edited, and no new one is written
  (`DETECTION_CHECKS_ENABLED=false` stops them). The Actions page is not
  shown; Actions already saved keep running, except the weekly Monitoring
  Coverage Scan and Check Review, which run on `legacy` only. Set
  `MONITORING_VERSION=legacy` to keep the Monitoring and the Actions page
  from before. `off` removes the Monitoring page and runs no monitor of
  either kind. The data of both versions is kept whichever is chosen. Set the
  same value on the server and the Celery worker. A Helm upgrade run with
  `--reuse-values` does not pick up the new chart default and needs nothing
  set: without the value an install runs `actions`.

## [1.5.35] - 2026-12-09

### Changed
- **Breaking:** kubeconfig upload is off unless you turn it on. Set
  `KUBECONFIG_UPLOAD_ENABLED=true` (Helm: `config.KUBECONFIG_UPLOAD_ENABLED`)
  before upgrading if clusters were added by uploading a kubeconfig; until
  then they are not listed and cannot be reached. It needs pod isolation
  (`ENABLE_POD_ISOLATION=true`), so it works on Kubernetes installs only: a
  saved kubeconfig now runs in a fresh terminal pod, never in Aurora's own
  containers. An uploaded kubeconfig must hold its credentials inline (no
  helper program, no token file) and point at an HTTPS server.
- Connectors that take a server address (Jenkins, Splunk, Jira, Confluence,
  Elastic, RabbitMQ, Sentry and others) can be told to refuse private network
  addresses with `CONNECTOR_ALLOW_PRIVATE_TARGETS=false`, for deployments
  where people outside your organization can add a connector. Docker Compose
  and the Helm chart ship it as `true`, so connectors that point at internal
  hosts keep working. A Helm upgrade run with `--reuse-values` does not pick
  up new chart defaults: set `config.CONNECTOR_ALLOW_PRIVATE_TARGETS` yourself
  there, because without it the address is refused. Loopback and link-local
  addresses are refused either way.
- Helm: `config.ENABLE_POD_ISOLATION` now defaults to `"true"`, so agent
  commands run in separate terminal pods unless you set it to `"false"`.
  Docker Compose keeps it off, since it has no Kubernetes to start those pods
  in. If your values file sets the key, your value still wins.
- Helm: terminal pods can send DNS queries only to the cluster's DNS pods
  (`k8s-app: kube-dns` in `kube-system`), and can no longer reach link-local
  addresses (`169.254.0.0/16`) or the shared range (`100.64.0.0/10`). If your
  cluster's DNS is something else, such as OpenShift's or a node-local DNS
  cache, set `terminalNetworkPolicy.allowDnsToAnyAddress: true` before
  upgrading, or agent commands cannot resolve host names.
- Helm: the API host (`ingress.hosts.api`) now routes only a fixed list of
  paths: health checks, setup script downloads, sign-in callbacks and
  webhooks. Set `ingress.restrictApiPaths: false` to keep the earlier ingress,
  where every path on the API host reaches the backend.
- Helm: the MCP server stays reachable from outside the cluster at `/mcp`.
  Set `ingress.publishMcp: false` to stop routing it. See
  [Kubernetes deployment](website/docs/deployment/kubernetes.md#api-host-paths).
- Revoking a cluster agent's token, or letting it expire, now cuts the agent
  off: no further command is sent to it, and its open connection is closed at
  its next heartbeat (within a minute by default).

## [1.5.34] - 2026-12-07

### Fixed
- Pod isolation (`ENABLE_POD_ISOLATION=true`) can run commands on a real
  cluster. With it on, a command runs only in a terminal pod, and these kept
  that pod from starting, taking a command, or reaching a cloud API:
  - The celery worker had no access to create terminal pods, so background
    investigations and checks lost every cloud command. It now gets the same
    access as the server and chatbot.
  - The Role allowed `create` on `pods/exec` but not the `get` the Python
    client uses, and no `patch` on pods.
  - An empty `TERMINAL_IMAGE` was passed through instead of resolving to the
    server image.
  - The pod was sent an empty runtime class name, which the API server
    rejects, with a `Never` pull policy.
  - On EKS with the VPC CNI policy engine no hostname resolved inside the pod:
    the network policy's private-range exclusion won over its port-only DNS
    rule. The policy now also allows DNS to the cluster's DNS pods by name.
  - `gcloud` found no account or project, which were only in a file on the
    calling service's disk. Both now travel as environment too.
  - Each check kept its own terminal pod for as long as it ran more often than
    the idle timeout: one pod per check. A check's pod is now deleted when its
    run ends.

  With isolation off, nothing changes except that `gcloud` is also given its
  account and project as environment. With it on, an upgrade restarts the
  worker with a service-account token mounted.
- Laptop CLI: `aurora setup` connects the laptop itself, instead of leaving it
  offline until the next coding-agent session, and the Claude Code monitor
  command it writes on Windows parses in PowerShell (#908). The install script
  now asks for CLI 0.1.1.

## [1.5.33] - 2026-12-07

### Added
- Slack: people can DM Aurora. A direct message is answered like an @mention:
  it runs as the sender's own Aurora account (a member without one is refused,
  or answered as a general viewer when the org allows unregistered Slack
  users), and Aurora replies in a thread under the question. A new top-level
  message within two hours of the latest chat's last activity (usually
  Aurora's last answer) carries on that chat unless it was cancelled or
  deleted; a reply inside a chat's thread always carries on that chat. Files and broadcast thread replies count; edits,
  deletions and bot messages in the DM start nothing. The Slack app needs the `message.im` bot event and
  App Home's "Allow users to send Slash commands and messages from the
  messages tab"; without them nothing changes.
- Model routing for alert investigations (`MODEL_ROUTING`, off by default). A
  cheap model gathers the evidence and the strong model (`RCA_MODEL` unless
  `MODEL_ROUTING_STRONG_MODEL` is set) reviews the draft and writes the
  conclusion, taking over the investigation when the review finds gaps. Both
  models stay on the install's provider, and on its defaults routing never
  uses a model larger than `RCA_MODEL`. Aurora learns per org which kinds of
  alerts the cheap model can conclude alone, and keeps auditing a share of
  them. Admins can turn it on and tune it per org in Settings; the Usage tab
  shows savings against `RCA_MODEL`, and incident cards show who concluded
  and take feedback. Only background incident RCAs are routed.

### Security
- Bump dompurify to 3.5.0 and the npm_and_yarn dependency group.

## [1.5.32] - 2026-12-03

### Added
- Aurora CLI (`aurora`, npm package `aurora-sre`): install it on an
  engineer's laptop and Aurora runs read-only commands there (kubectl, aws,
  gh, gcloud, az) through the logins the machine already has, pinned to the
  profile, context and GitHub owner chosen at `aurora setup`. Every command is
  checked as read-only twice, on the laptop and on the server, and recorded
  with the laptop and the person whose login ran it. `aurora setup` also
  connects the coding agents on the machine (Claude Code, Codex, Cursor and
  others) as an MCP server, so findings reach the engineer there. Connected
  laptops are listed on the Laptops page, where they can be disconnected.
  `LAPTOP_RUNNER_ENABLED` (default on) turns the feature on;
  `LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED` (default off) lets `aurora setup`
  start without an account and claim the laptop later with a link.
- GitLab: the GitLab tool can now read a file, find text in a file, list a
  directory tree and search code in a project, so an investigation can read
  the code behind a failing service, not only its merge requests and
  pipelines.
- Text messages: Aurora can text people about incidents and answer questions
  they text back, through Linq. A phone number belongs to one person, like a
  contact method on a profile: everyone, whatever their role, adds their own
  under Settings, Account, and confirms it by texting a code to Aurora's
  number. Incident texts go only to confirmed numbers, and Aurora never texts
  a number that has not texted it first. An admin
  sees every number in the organization, can switch one off or remove it, and
  can put a number on a member's account; its code is then shown to that
  member only. When an investigation finishes, the cause it found is texted,
  cut to fit a text, with a link to the incident. With two or more people who
  can be texted, it goes to the people the incident concerns, not to everyone:
  the routing run that already chooses team channels also chooses them, from
  a rule in memory about who is told, the author of the change the
  investigation blames, and the members of the Slack channel that owns the
  service. When nothing identifies anyone, or that run does not start or ends
  without choosing, everyone is texted. A Dynamic alerting "worth a look"
  notice is texted too (to everyone, it is not routed), whether or
  not the organization has Slack, and only on a weekday daytime of the person
  being texted: each person has a timezone under Settings, Account, which
  starts as that of the browser their number was added from and is theirs to
  change. A finished investigation is texted at any hour. A question by text
  is answered read-only, as
  the person the number belongs to and with their role: a viewer may ask only
  while "Viewers can run chats" is on, as in Slack. A number asks at most 100
  questions a day. Questions in one conversation are answered one at a time,
  in the order they were sent: a text sent while Aurora is still answering
  waits for that answer, so it is answered knowing it. Texting STOP switches
  a number off and START switches it
  back on. A number is confirmed for one person across the install, the last
  to text its code from that phone; a number that is only waiting for its code
  claims nothing, so nobody can keep a number from its owner by typing it in.
  Each organization gets two switches (Texts, Dynamic alerting), both on once
  a number is added. The numbers and switches are also managed from a Text
  Messages card on the Connectors page and in Settings, and the switches show
  under Activity, Features.
  Texting stays off unless `LINQ_API_TOKEN` and `LINQ_PHONE_NUMBER` are set;
  inbound texts also need `LINQ_WEBHOOK_SECRET` and a Linq webhook
  subscription for `message.received` pointing at `/text/inbound`. The card
  and the docs list these steps.
- Monitoring: each monitor now reads in plain words. A row shows a title that
  says what it watches, the last value in its unit with the healthy condition
  ("18.1 GB. Healthy above 2 GB."), the system, and when it last ran. Aurora
  writes the title, the unit and a priority once per monitor with one small
  model call, asked for by the scheduler when a monitor has none yet. Opening
  the page only reads.
  The call is given the monitor's definition, never what its command printed.
- Monitoring: a priority on every monitor (Critical, High, Medium, Low), shown
  as a tag, sortable, with a Priority filter kept in the URL. An editor can
  change it in the open row; Aurora does not overwrite a priority a person set.
- Monitoring: a Stale status. A monitor whose last run is older than twice its
  interval plus 10 minutes no longer reads OK or Firing, and the row says what
  its last result was. A monitor that should have run and never did is Stale too.

- Monitoring: Create monitor, at the top right. Say what to watch in one
  sentence and Aurora writes the monitor in a background session, with the
  same read-only and command checks a chat gets. The request shows in the list
  while it is being written, and if Aurora cannot write it the row says why.
  A monitor asked for this way is the requester's, like one asked for in a
  chat, so it opens an incident when it fires.
- Monitoring Coverage Scan: it now audits the monitors Aurora already runs
  before adding new ones. One whose command stopped working is fixed; one
  whose asset is gone, or that a working alert now covers, is removed. This
  also applies to the weekly run. An org that edited the scan's instructions
  keeps its own text until it restores the default.
- Monitoring: a cycle icon beside each monitor's last-checked time. Clicking
  it runs that monitor through the worker at once, as the scheduler would,
  with the same result when it fails. The same icon beside the column's name
  runs every monitor in the list as it is filtered. A paused monitor is left
  out.
- Monitoring: a monitor can be a question. Some things have no single number
  that is healthy or not ("is pull request review working for every customer
  that opens pull requests?"). Aurora asks such a question again on a
  schedule, a day by default, by investigating with the rules an RCA follows,
  and answers OK, Problem or Not sure in a few sentences. The first Problem
  opens an incident; later answers change nothing until one says OK. Every
  statement in an answer is checked against what Aurora's tools returned in
  that look: it is sent back twice to say only what they show, and anything
  still not shown is listed under the answer as not confirmed. When the check
  itself cannot run, the answer is kept and marked as not checked. Only a
  person can start
  one: Create monitor now chooses between a
  check, a question, or both. Questions are in the same list, with their own
  cycle icon. The icon in the header runs every monitor and asks every
  question in the list; one that could not be started says so on its row.
  Picking a sort orders monitors and questions together.
- Infrastructure discovery also writes down the product, when code or
  documentation is connected: what each feature does for a
  customer, what "working" means for one customer, and where the outcome is
  recorded. It is kept as the memory entry "Product Context", which
  investigations and questions read first.

### Changed
- Monitoring: Aurora no longer removes a monitor a person asked for or vouched
  for when nobody is there to decide (a scan, the Check Review). It may still
  fix its command; its reason for wanting it gone is kept and shown in that
  monitor's row for a person to act on. A fix to the command alone no longer
  stops a monitor a person asked for from opening incidents, and the row of
  any monitor Aurora changed with nobody present says when and why.
- Monitoring: the "Open incidents when it fires" button is gone. When a
  monitor opens incidents is Aurora's call, from its record.
- Monitoring: the open row leads with the plain facts; the command, the kind
  and the run counts are under a closed Details, with the trash can on the
  same line. The page says "monitor" where it said "check".
- Monitoring: a trash can in the open row replaces "Stop this check". The
  monitor stops running and leaves the list, and its record is kept. Deleting
  is not a ban. Aurora's memory is told who deleted which monitor and when
  (the entry "Deleted Monitors"), the Monitoring Coverage Scan reads it before
  it writes anything, and Aurora may write that monitor again when it judges
  it is needed. Saving the name of a monitor a person deleted brings it back
  with its history. The same goes for a question, and for a monitor a person
  asks Aurora to stop in a chat. A viewer still does not see the last value
  and cannot delete or rank a monitor.

### Fixed
- Monitoring: the instructions for writing a monitor said a cloud provider's
  command may pipe into `grep -c`, `jq` or `wc -l`. It cannot: the command
  runs with no shell, so such a monitor errored on every run. The text now
  says to shape the output with the CLI's own options.
- What a tool returned is no longer written to the worker log. One line
  logged every tool result in full. The log now records only how long the
  result was.

- MCP tokens: admins can list every token in their organization with its
  owner, the owner's role and when it was last used, and revoke any of them
  (Settings, Organization, MCP, Everyone). A token can be created read-only:
  it then does only what a Viewer can do, whatever its owner's role. Creating
  and revoking a token are written to the audit log. A token past its expiry
  is listed as expired.

- MCP tokens: connector limits set on the Access tab now apply to calls made
  with an MCP token, by the owner's role and team, as they already do in chat
  and Slack. A connector the owner may not use is not listed to the MCP client
  and a direct call to it is refused. Before, a token could query a connector
  its owner had been closed out of.
- MCP tokens: removing a member from an organization now revokes their MCP
  tokens, and a token whose owner is no longer in the organization does not
  resolve. Before, the token stayed active after its owner was removed.
- Custom MCP servers: a tool result now passes through the same secret
  redaction as Aurora's built-in tools before the model or the chat sees it,
  whatever its size. A tool set to Confirm always asks first: organization tool
  permissions for built-in tools are never applied to a custom server's tools.
  A call that fails (timeout, unreachable server, rejected credentials) is
  reported to the agent as a short `mcp_call_failed` error with the kind of
  failure, not as an empty result, and the error text carries no credential.
  The docs no longer describe supplying an OAuth client ID by hand, which
  Aurora has no field for, and state that loopback and link-local addresses
  are refused whatever `MCP_ALLOW_PRIVATE_TARGETS` is set to.

## [1.5.31] - 2026-12-01

### Fixed
- Actions: built-in actions now reach every organization. Before, they were
  added to an org only when someone loaded the action list or resolved an
  incident, so the Monitoring Coverage Scan added in 1.5.30 had reached no
  existing org. A new org now gets them when it is created, and existing orgs
  get any missing ones once per server start (a background backfill, one pod
  at a time). If the broker is down at startup, that start's backfill is
  skipped (logged) and runs at the next start. The backfill makes an org admin
  the owner, or another org member when the org has no admin. A built-in that
  has never run first runs at a point spread across its interval, so seeding
  every org at once doesn't start the same run in every org in the same
  minute.

## [1.5.30] - 2026-11-30

### Added
- Alerts: CloudWatch over SNS now also accepts Amazon Q custom notifications
  and plain-text SNS messages as alerts. Recovery and test notifications no
  longer open an incident or start an RCA. The first notification that
  connects CloudWatch is recorded without an RCA, as before, and the topic it
  came from is now saved, so later deliveries from another topic are refused.
- Slack: a finished RCA can be posted as a reply under the original alert's
  message in Slack, for CloudWatch (Amazon Q), Sentry, PagerDuty and
  incident.io alerts. Each source has its own switch. A retried reply is not
  posted twice in the same thread.

- Models: Gemini 4 Neon (`gemini-4-neon`) in the Google and Vertex pickers,
  priced at $3/$15 per 1M tokens ($0.15 cached input). On Vertex it is served
  from `global` and the `us` and `eu` multi-regions, not from single regions.
  Neon thinks at `high` by default and rejects `minimal`, so the safety judge
  uses `low` on it; a Flash-Lite `GUARDRAILS_LLM_MODEL` is still the faster judge.

- UI: two buttons at the top right of the Incidents page. New chat opens the
  chat page. Declare incident opens it with the RCA button already on:
  describe the problem and send, and Aurora opens the incident and
  investigates it.

- UI: a light theme. Choose Light, Dark or System under Settings → Account →
  Appearance; the choice is remembered on that device. Dark stays the
  default. Pages that paint their own dark background (sign-in, onboarding,
  some connector setup pages, the incident page's Next steps console) stay dark
  in both. The incident page's Ruled Out & Not Checked box follows the theme.

- UI: Activity → Features: every feature that can be turned on or off, in one
  place, so nobody has to open each connector's page to find its switches. The
  tab is shown to admins only.
  - One short group per connector, shown once that connector is connected,
    with a name and a control on each line: automatic RCA per source (Jira,
    ServiceNow, incident.io, Dynatrace, Splunk, Elastic, Spinnaker, Jenkins,
    CloudBees), and what Aurora writes back (Jira comments, ServiceNow work
    notes, incident.io updates, PagerDuty notes, Slack and Teams cards, Google
    Chat notices).
  - Also grouped: Aurora itself (automatic discovery and the six built-in
    jobs: Monitoring Coverage Scan, Check Review, Memory Consolidation,
    Generate Postmortem, Alert Gap Audit, Right-Sizing Audit), dynamic
    alerting under Slack, pull request review per GitHub repository, and the
    email notices.
  - Each control reads and writes the same setting as the one on the feature's
    own page, so the two always agree. Who may change a feature is unchanged.
  - Each group's heading links to that page, where settings made per item
    (filters, channels, Bitbucket repositories) still are. Roles, command
    rules and tool permissions stay in Settings.
  - Google Chat's investigation notices had a setting but no switch anywhere;
    this is the first place it can be turned off.

### Changed
- Slack: the investigation started, complete and failed cards are no longer
  posted to the incidents channel; the finished RCA goes to the original
  alert's thread where one is found.
- RCA: a report that reaches the model's output limit is saved with a note that
  it was cut off, instead of failing the investigation. Only an empty report
  fails. On Bedrock the report may now use up to 16K output tokens.

- UI: the sidebar is Incidents, Monitoring, Activity, Connectors.
  - Monitoring is the former Checks page (`/checks`).
  - Activity is the former Monitor page (`/monitor`), with five tabs: History
    (the former Chat history), Memory (the former Artifacts), Audit Log, Usage
    and Features. Usage is the Usage & Cost section that was in Settings, still
    for admins only; its date range is the same Period filter the other tabs
    use.
- UI: Incidents, Monitoring and Activity share one structure: the title, the
  tabs where a page has them, one bar with one-click filters and the search,
  then an open table (no box around the list or around each row). Filters,
  search and sort are kept in the URL, so a view can be linked.
  - Incidents: one line per incident with columns for service, severity,
    status, alerts and when it last fired. Click a column name to sort. Filter
    by status, severity and how recently it fired; search by title or service.
  - Monitoring: filter by status (the counts that were stat tiles are on the
    filters), search, and sort by column.
  - Activity → History and Audit Log: the 7d / 30d / 90d range is a Period
    filter in the bar, no longer in the top right corner.
  - Activity → Memory: artifacts and memory entries are the same records, so
    they are one list. A tag gives each record's type (Artifact, Context,
    Infrastructure, Learned, Postmortem, Runbook); filter by it, search, and
    sort by column. A row opens the record with its version history.
- UI: every page shares one frame: the same width and left edge, the same
  title, the same tab bar and the same tags. Severity tags read "Critical"
  instead of "critical severity". A page's tabs sit beside its title, so the
  filter bar is at the same height on every page.
- UI: the Connectors page has the same filter bar as the other pages: the
  category filter (several can be on at once) with the search at its right
  end. The connector cards are unchanged.
- UI: Settings is a page (`/settings`) in the same frame as the other pages,
  no longer a window over the app. A gear beside your name in the sidebar
  (above the avatar when the sidebar is collapsed) opens it; the account menu
  under your name now holds only your email and Sign out. It has four tabs:
  - Account: profile, role, password, theme, terms of service.
  - Organization: overview, members and teams, invitations, MCP, access, SSO.
  - Aurora: dynamic alerting (it was in the organization overview),
    notifications, infrastructure discovery, clear Terraform state.
  - Security: command policies and action tool permissions.

### Removed
- UI: Actions is no longer in the navigation. The page is still served at
  `/actions`, and actions that exist keep running. A manual action is run from
  that page; the incident page's Actions button is gone.
- UI: the sidebar's New Chat entry and its list of your past chats. The chat
  page is still at `/chat`, opened with New chat on the Incidents page.
- UI: the Fleet, SRE Metrics and Execution tabs of the Activity page, and the
  Tool calls view of its History tab. With them go the MTTS, MTTR and MTTD
  tiles and charts and the list of every tool call; the backend endpoints
  behind them are unchanged, and each incident still has its own Waterfall.
- UI: the Resolve Incident button on the incident page. An incident can no
  longer be marked resolved from the UI, so nothing there starts a postmortem;
  incidents that are already resolved keep their Postmortem button.
- UI: from Settings: the Memory section (the same records are Activity →
  Memory, which has the upload button; the full memory manager is still
  served at `/manage-org/knowledge-base`), the Usage & Cost section (now
  Activity → Usage) and the organization's Activity feed.
- UI: the "Noticed in Slack" section of the Monitoring page. The record of what
  Aurora noticed in Slack is no longer shown anywhere in the UI; the backend
  still keeps it.
- UI: the Merged section of the incidents list (nothing has been able to merge
  an incident since the manual merge was removed) and the "Show retired" switch
  on Monitoring (retired checks are no longer shown in the UI).

## [1.5.29] - 2026-11-29

### Added
- Detection: the Monitoring Coverage Scan, a new built-in action (Actions page,
  on by default, weekly, and right after prediscovery maps a new integration).
  Aurora lists each asset,
  finds what already monitors it (the provider's monitors and alarms, and its
  own checks) and saves a read-only check for each failure nothing watches.
  It does not duplicate a working alert. A check for an asset with no other
  monitoring, whose command passes when it is saved, opens a case when it
  fails from the start, instead of waiting to earn it. What is covered, and what is left open, is kept in the
  "Monitoring Coverage" memory entry. Separate from the Alert Gap Audit, which
  reads alert definitions in repos and opens PRs.

### Changed
- Detection: an incident's check is now written at the end of its RCA, not by
  the postmortem. The postmortem only runs when someone clicks Resolve, so teams
  that read RCAs in Slack never got one.

### Fixed
- Investigations: a burst of alerts no longer drops RCAs. Before, an alert over
  the background-chat limit (5 per user per 5 minutes, shared with actions and
  other background runs) got no investigation at all, and 20 minutes later
  showed "Investigation Failed". Every alert webhook now starts its RCA
  through one shared helper with a per-org budget for alert RCAs (5 per
  5 minutes, 30 per hour, 6 running at once). An alert over budget is queued
  on its incident ("Not investigated yet", with the reason) and started
  automatically when budget frees up, each with its own investigation, most
  severe first and then oldest first. Any queued incident can be started by
  hand with "Run investigation now". The stale-investigation sweep no longer
  fails incidents that are deliberately waiting. Actions, team routing and
  other background runs keep their own limit and no longer use up the alert
  budget.
- Investigations: that per-user limit for manual RCAs, actions and other
  non-alert background runs is now 20 per 5 minutes instead of 5. Set
  `BACKGROUND_CHAT_RATE_LIMIT_MAX` to change it (clamped to 1–1000).

## [1.5.28] - 2026-11-27

### Fixed
- Dynamic alerting for Slack stays within Slack's rate limit. Where Slack
  allows an app about one read of a workspace's messages a minute (an app that
  is not in the Slack Marketplace), most reads were refused, each reading task
  ran for 90 seconds, and after three refusals the new messages in a channel
  were skipped. Aurora now learns the limit per workspace, spaces its calls,
  and goes on with a half-read channel on the next turn. A refusal for asking
  too often, or Slack being unreachable, no longer counts against a channel.
  Channels with no new message are looked at every 30 minutes in such a
  workspace, where Slack sends Aurora message events for them, and a deleted
  thread no longer fails its channel. Aurora's other reads of Slack messages
  (the agent's channel history and thread tools, alert threading) go ahead of
  this background reading, which shares the same limit.
- Change gating reviews a pull request stacked on another open pull request's
  branch. It was skipped as not targeting the default branch.
- Actions are scoped to their own organization in the query itself. Where the
  database role bypasses row-level security (the default compose Postgres
  user), one organization's on-incident actions ran on other organizations'
  incidents, and scheduled actions were dispatched once per organization.

## [1.5.27] - 2026-11-25

### Added
- Detection checks: Aurora can save read-only commands with a healthy
  condition and run them by itself on a schedule, with no model call per run.
  A check Aurora wrote starts silent and has to earn the right to open an
  incident from its own record; a check a person asked for, or vouched for on
  the new Checks page, does not have to wait. Checks that stop being useful are
  reviewed and retired. On by default; `DETECTION_CHECKS_ENABLED=false` turns
  the whole feature off (no runs, no agent tools, no page).
- Detection checks can read a time span of logs or metrics (`{from}`/`{to}`),
  are replayed over the incident they were written for before they are saved,
  and are replayed again weekly while that incident's data lasts.
- A check that has been failing for two hours without having earned an
  incident may be mentioned once in the incidents channel, on a weekly budget
  per channel, with buttons to say it is not a problem or to stop the check.
- Dynamic alerting for Slack: one slider in Settings (Organization), from Off
  to Speaks freely, for how much Aurora does in channels without being asked.
  It starts at Off for every organization and only an admin can move it. Above
  Off, Aurora reads the public channels it is in, looks into problems people
  mention, and from "Speaks when sure" replies in the thread. A reply is posted
  only when a second model finds every statement in it in the output of the
  commands the investigation ran. One channel is set apart by telling Aurora
  ("be quieter in #payments"); private channels are read only when named.
  `DETECTION_CHAT_INTAKE_ENABLED=false` removes the option for the install.

### Changed
- The gap audit and postmortem prompts may save a detection check. Built-in
  actions whose instructions nobody edited now follow the shipped text.
- Scheduled runs of a saved check skip the command gate's conversation judge
  for that exact command only; every other gate still runs on each execution.

## [1.5.26] - 2026-11-23

### Added
- GitHub Enterprise: Aurora works with GitHub Enterprise Cloud (`*.ghe.com`)
  and GitHub Enterprise Server. Set `NEXT_PUBLIC_GITHUB_APP_SLUG` to the App's
  full URL (for example `https://acme.ghe.com/apps/acme/aurora`) and the install
  link, OAuth, API calls, links and the GitHub MCP server all use that host.
  The API base is derived from it; `GITHUB_API_URL` overrides it when needed.
  A bare slug keeps working on github.com as before.

### Changed
- GitHub: `NEXT_PUBLIC_GITHUB_APP_SLUG` and `GITHUB_API_URL` must be `https://`
  URLs without credentials; other values are ignored with a warning. A value
  that is neither a slug nor a URL (an App URL without `https://`) disables
  the install link instead of building a broken one.
- GitHub connections are tied to the host that issued them: after repointing a
  deployment to another GitHub host, users reconnect GitHub. Stored OAuth
  tokens, linked GitHub identities (new `users.github_host` column, added at
  startup) and PR closes from Aurora never cross hosts.
- GitHub Enterprise installations show the account's initial instead of an
  avatar, since enterprise hosts only serve avatars to signed-in users.

## [1.5.25] - 2026-11-16

### Changed
- Investigations: an RCA that stops before it finishes (time limit, stall
  check, an error, or a worker that died) no longer fails with nothing to
  show. If it gathered any evidence, that evidence is summarized as a partial
  report, marked "Investigation incomplete", with what was not checked.
  "Investigation Failed" now only appears for a run that gathered nothing.
  A partial report is not used to fold recurrences or added to the Incident
  Index, and it updates the Slack, Teams and email cards without posting back
  to PagerDuty, incident.io or ServiceNow or routing to team channels; those
  wait for a finished report. The incident page no longer marks a quiet investigation as an error
  on its own; it keeps checking while it runs.
- GitHub App: the webhook secret set in an env var now takes precedence over
  the secrets backend (it used to be a fallback). If both are set, make sure
  the env value is current before upgrading.
- MCP servers start with an allowlisted environment plus their own
  credentials instead of a copy of the server's, so they no longer receive
  server secrets.

### Added
- Investigations: an RCA that stopped before it finished can be continued from
  the incident page or its Slack card ("Continue investigating"). It picks up
  in the same session with everything gathered so far and a fresh time budget,
  then updates the report and the card in place. Up to three continuations per
  incident.
- GitHub App: the private key and webhook secret can be set as env vars
  (`GITHUB_APP_PRIVATE_KEY`, `GITHUB_APP_WEBHOOK_SECRET`) instead of the
  secrets backend; when set, they are used and the backend is not called.
  In Helm, set them under `secrets.backend`.
- Monitor: a Chat history tab for auditing every chat and tool call in the
  organization, with search, filters, failure categories (permission, blocked,
  not connected, ...) and a read-only transcript. Admins can always use it;
  editors only when "Chat history audit" allows it in Organization settings.
- RabbitMQ: connect more than one broker. Each broker is its own account,
  keyed by its management host and port, with an optional name. The connector
  page lists every broker and can remove one at a time. Agent tools take
  `account_id` to target one broker, query every broker the caller may use
  when it is omitted (up to five; past that the agent must pick one), and
  `rabbitmq_list_brokers` lists them. A fan-out splits the output evenly across brokers.
- RabbitMQ: queue details now include dead-letter and limit settings applied by
  policy, whether the backlog is growing, the connection behind each consumer,
  and quorum leader and members. Nodes report network partitions.

### Fixed
- RabbitMQ: bindings for a queue that does not exist return an error instead of
  the default-exchange binding RabbitMQ reports for any name. A regex-looking
  queue filter with no match says the filter is a substring, and a capped
  `page_size` is reported. Connector access
  can grant each broker to a role or team on its own. An existing single
  connection keeps working with no action needed.
- Prediscovery no longer re-runs on every token refresh or credential re-save;
  it runs when a connector is newly connected or reconnected.

## [1.5.24] - 2026-11-12

### Fixed
- GitHub App: every install ends with an Aurora account and repos enrolled
  for PR review. Installs that did not start on the website no longer hit an
  error page, a GitHub outage during install no longer counts as "no repos",
  and repos granted after install are enrolled.
- GitHub App: an installation another organization has linked is never linked
  again, and every link path takes a per-installation lock.
- GitHub App: repos removed in the repo picker stay removed across logins,
  relinks and the hourly sync.

### Added
- GitHub App: a new installer whose GitHub email already has an account can
  finish linking after signing in, and a signed-in user can connect a new
  install to their current organization.
- GitHub App: an hourly sync enrolls repos whose webhook was missed and drops
  repos GitHub no longer grants. `backfill_installation_repos` repairs named
  installations by hand.

## [1.5.23] - 2026-11-12

### Fixed
- Slack, RCA: a Gemini 4 model's thinking no longer replaces the answer. A
  reply whose final message came back as content blocks (thinking plus text)
  was treated as empty and overwritten with the streamed text, thinking
  included, so Slack could show the model's reasoning instead of its answer.
  Gemini 4 no longer returns thought summaries at all; the model still reasons.
- Slack: replies keep text after a `<` comparison (for example
  `< 150 MB`). Angle brackets used to be stripped as HTML and could swallow the
  remediation steps that followed.
- Safety judge: Gemini 4 models use the `low` thinking level, which they
  support, instead of `minimal`.

### Changed
- Python dependencies: `google-genai` 2.20.0 and `langchain-google-genai`
  4.4.1, which handle Gemini 4 content and tool-call thought signatures.

## [1.5.22] - 2026-11-11

### Added
- PagerDuty: the RCA note ends with up to three suggested next steps, read
  from a new "## Suggested Next Steps" section of the RCA summary (one line
  each, under 200 characters, action first). Each step is capped at 240
  characters and the note cap rises to 2,800 characters to fit them.

### Changed
- Agent: each cloud command goes through the LLM safety judge once instead of
  twice, and each large tool output is summarized once instead of twice. That
  removes an LLM call from every cloud command and every oversized tool output
  in RCAs, actions, web chat and Slack answers. With a rule marked "Always
  allowed", the judge is now skipped end to end.

### Fixed
- PagerDuty: a page the recurrence agent folds into an earlier incident now
  gets a short note on its own PagerDuty incident: which incident it repeats
  and when, that incident's root cause in a line or two, and a link to it.
  Folded pages used to get no note. One note per incident, only when PagerDuty
  notes are on for the org, and none when another Aurora incident already
  noted the same PagerDuty incident.
- Investigations: a long model step or a long command no longer gets an
  investigation reported as a dead worker. A running investigation refreshes
  its session every 30 seconds, so a killed worker is caught within 3 minutes
  (incidents) or 5 minutes (chats), and one stuck on a call that never returns
  is stopped after 10 minutes without progress instead of at the time limit.
- Chat: a reply left on "Thinking…" because its worker was killed (out of
  memory, eviction) or stopped is replaced with an error in Slack, Google Chat,
  Teams and the chat transcript.

## [1.5.21] - 2026-11-09

### Added
- Helm: Vault can auto-unseal with Azure Key Vault (`vault.seal.type:
  azurekeyvault`), authenticating through AKS Workload Identity. The docs cover
  Key Vault and identity setup, and migrating an existing manually unsealed
  Vault in place with `vault operator unseal -migrate`.

## [1.5.20] - 2026-11-09

### Added
- RabbitMQ: read-only connector for the management HTTP API. It signs in with
  a `monitoring` user and lets the agent read cluster overview, node alarms,
  queue depth, consumers, exchanges, bindings, connections and health checks.
  It cannot publish, purge or dequeue messages. TLS verification is controlled
  by `RABBITMQ_SSL_VERIFY`.
- incident.io: the agent can look up an alert by its incident.io alert id or by
  the source system's id (`deduplication_key`), and gets back the alert and any
  incident it is attached to.

### Fixed
- Azure: an Ask-mode token refresh no longer overwrites the stored agent
  principal with the read-only one, and a refresh no longer schedules
  infrastructure prediscovery.

## [1.5.19] - 2026-11-06

### Fixed
- Slack: the onboarding GitHub, GitLab and GCP tiles start the connection
  instead of leaving people on the generic connectors page. GitHub opens its
  connect dialog through `/connectors?connect=github`.
- Slack: the "logging you in" panel stays up long enough to read after a
  Slack sign-in.

### Security
- Bump pyasn1 to 0.6.5.

## [1.5.18] - 2026-11-05

### Fixed
- Slack: "Continue with Slack" and "Add Aurora to Slack" read the backend URL
  at runtime. In prebuilt images the links stayed on the frontend host, so
  "Continue with Slack" sent the visitor back to sign-in.
- SSH: connection checks no longer return exception text to clients, and a
  malformed jump command reports its own parser error.

### Security
- Bump langgraph to 1.2.14 and dnspython to 2.9.0, and pick up the open npm
  security updates.

## [1.5.17] - 2026-11-05

### Added
- Slack: one-click "Add to Slack" signup, Sign in with Slack, a welcome DM,
  an App Home setup checklist, and a sample demo incident. Hosted only
  (`HOSTED_SIGNUP_ENABLED=true` plus Slack OAuth credentials). Self-hosted
  installs keep invite-only registration. `MARKETING_SITE_URL` sets where a
  cancelled install returns to.

### Changed
- Slack: the `groups:write` scope is no longer requested.
- Database: `users` gains `slack_team_id` and `slack_user_id`, added
  automatically at startup.

### Fixed
- Chat: retry when Bedrock rejects a forced `tool_choice`.

## [1.5.16] - 2026-11-03

### Fixed
- Celery workers: pin kombu 5.6.2. kombu 5.7.0, published 2026-11-03,
  refuses redis-py older than 6.1.0, and the 1.5.15 image installed it because
  kombu was unpinned. Celery stays 5.3.6 and redis-py stays 5.0.1. The API,
  frontend, chatbot, and MCP do not open that transport.

## [1.5.15] - 2026-11-03

### Changed
- Helm: `image.registry` defaults to `ghcr.io/arvo-ai`. The release digest
  overlay pins digests only, so installing with just
  `values.images-<version>.yaml` still pulls the published images, and a
  private registry in your values file is left in place.

### Fixed
- Helm: `make deploy-build` records the new tag on `image.tag` for the stock
  `aurora-server` and `aurora-frontend` names. It sets
  `image.images.server.tag` only when the server repository is renamed, and
  drops a stock per-image tag left from an earlier run. A digest overlay and
  `--set-string image.tag=` apply to those stock images again.
- AWS Ask mode: a role named `AuroraReadOnly-*` or `AuroraReadOnlyRole` is
  assumed without the read-only session policy, so a call `ReadOnlyAccess`
  already allows is no longer rejected. A configured read role was already
  assumed that way. Ask mode on any other role still applies the session policy.

## [1.5.14] - 2026-10-28

### Changed

- Investigations: the wall-clock limit is `INVESTIGATION_TIMEOUT_SECONDS`,
  defaulting to one hour (was a hardcoded 30 minutes). Values outside
  120–10800 seconds are clamped. A restart is required. On Kubernetes the
  worker termination grace and the nginx proxy timeouts rise with it, so a
  longer limit is not cut off by the pod or the ingress.

### Fixed

- Command policy: an allow rule can be marked read-only, so a custom SSH
  command the Ask-mode classifier does not recognize can still run. Agent-only
  rules stay out of Ask mode. A pipe into a shell, a reverse shell, and
  `rm -rf /` are refused in both modes, and an allow rule cannot lift them.
- Datadog metrics: a comma-separated query is fetched as one expression each,
  and a formula is rejected instead of Datadog's "exactly one expression" error.
- Confluence fetch accepts a page URL. A v2 pages 404 retries the v2 blog
  post route, which needs `read:blogpost:confluence`. Existing OAuth
  connections have to reconnect before a blog post can be read.
- Background investigations touch the session timestamp every 5 minutes, so the
  20-minute stall sweep no longer treats a live run as dead.
- Actions: a running run is stale five minutes after the investigation limit,
  measured from worker start. A queued run is stale after the greater of 35
  minutes and the investigation limit plus five minutes, so queue time is not
  counted as execution.
- Safety judge: thinking is shortened by default (`GUARDRAILS_DISABLE_THINKING`,
  set `false` to keep the model default). Gemini 3.6 Flash uses minimal.
  Gemini 3.8 Flash, Pro, and Argon use low. Gemini 2.5 Flash uses a budget of 0
  and 2.5 Pro uses 128. GPT-5 and the o-series use reasoning effort low.
  gpt-5-pro uses high. Later pro models and chat-latest use medium. Haiku 4.5
  and 5.5 get thinking disabled on Anthropic, native Bedrock, and OpenRouter.
  Ollama and OpenRouter only for weights with a think switch (Qwen3, DeepSeek-R1,
  QwQ, gpt-oss, Magistral). Opus and a plain Llama are left alone.
  `GUARDRAILS_LLM_TIMEOUT_SECONDS` sets the call cap (default 10, clamped to 5–60).
  A timeout tells the tool caller to ask an admin to raise that cap or switch
  `GUARDRAILS_LLM_MODEL` to a faster model.

## [1.5.13] - 2026-10-28

### Added
- Models: `MEMORY_SELECTOR_MODEL` pins the model that chooses memories for a
  turn. Unset, Aurora uses a small model the active provider can already call:
  Gemini 3.5 Flash-Lite, Claude Haiku 5.5, or GPT-5.6 Luna.

### Fixed
- Memory: the selector was the RCA model, so on a large bank it missed the
  prefetch window and injected nothing. It now reads up to 2000 memories,
  ranks them down to 100, and asks that small model. Haiku on Bedrock and
  the Anthropic API is told not to think. A reply cut off mid-list still
  injects the entries that finished. If
  the call does not finish, the agent is told to use the memory index and
  `read_memory` rather than treat the miss as "nothing relevant."

## [1.5.12] - 2026-10-27

### Added
- Access: admins limit which role may use each connector, and for AWS and GCP
  which account and credential that role gets. Teams are created on Members
  and teams. Each person belongs to one team, and a team can override the
  org rules. A connector the team has not saved still follows everyone.
  `cloud_exec` checks the caller after the command guardrail and refuses
  before any cloud login. The tool error names the role and team.
- Access: an org switch can stop viewers from starting a chat in Aurora or
  from Slack. Separate switches control whether viewers and editors may edit
  memory. Editors and admins can always chat, and admins can always edit
  memory. Until a switch is saved, viewers can still chat and editors can
  still edit memory.
- Models: Claude Haiku 5.5 is in the catalog. Usage tracking records cache
  read and write tokens.

### Changed
- Models: prompt caching follows the provider. Native Bedrock sends Converse
  cache points; the Anthropic `cache_control` flag was dropped before it
  reached the wire. A rejected cache marker is retried once without markers.
  With cost optimization on and `RCA_MODEL` unset, background RCA uses
  Claude Haiku 5.5 instead of Haiku 4.5.
- SSH: Ask mode allows a remote read (`journalctl`, `kubectl get`, `uptime`)
  when SSH is on the allow list. Remote writes, interactive SSH, and
  private-key reads stay blocked.

### Fixed
- SSH: Check Connection passes after a completed login. Firewalls and
  switches have no `whoami`, so a successful login was reported as a failure.
- Sidebar: nav icons stay visible when the sidebar is collapsed.

## [1.5.11] - 2026-10-22

### Added
- ServiceNow connector. Connect an instance with basic auth or OAuth client
  credentials, and receive incident events on a per-user webhook. Saved filters
  (priority, assignment group, category, state, optional encoded query) choose
  which incidents get an RCA. Auto mode makes that choice from an editable
  ServiceNow RCA policy. Work notes and resolving the ServiceNow incident are
  opt-in. The
  agent can search and view incidents, and, when write-back is on, add a work
  note, create or update an incident, and resolve it when the Aurora incident
  resolves.
- Slack: while a background investigation runs, the "Thinking…" placeholder is
  edited with elapsed time, completed tool calls, the tool currently running,
  and the agent's latest thought. Each edit is labelled as a progress note and
  replaced by the final answer. On by default every 30 seconds;
  `SLACK_PROGRESS_UPDATES_ENABLED=false` turns it off.

### Changed
- GCP: `bq query` and `bq wait` run for 300 seconds unless `cloud_exec` is
  given a `timeout` (capped at 600 seconds). Queries get a 10 GB billed cap
  and a 100-row cap unless the command sets its own, up to 1 TiB and 1,000
  rows. When a query hits its timeout, Aurora tries to cancel the job.

### Fixed
- Teams: @mentions and direct messages resolve the tenant under each org's
  row-level security context, so a connected tenant is no longer dropped as
  unknown. Install and remove events use the same lookup.
- Sessions: the session list counts messages in SQL instead of loading each
  chat's history, and is limited to 240 requests per minute per user. Server
  startup waits at most `DB_MIGRATION_LOCK_TIMEOUT` seconds (default 240) for
  the migration lock. A failed auth refresh backs off instead of calling
  `/api/auth/me` on every request.
- Celery: the worker runs under tini so exited cloud-CLI subprocesses are
  reaped. The API, chatbot, and beat are unchanged.
- Teams install: download the app package with Chrome or Edge, or turn off
  Safari's "Open safe files after downloading". Compressing the unzipped
  folder in Finder nests `manifest.json`, and Teams rejects the upload.

## [1.5.10] - 2026-10-16

### Added
- Microsoft Teams connector. Connect with a Microsoft work account, install the
  Aurora app in each team, and @mention it in a channel or a direct message to
  start an investigation. Incident cards, failure notices, and post-investigation
  routing post as the Aurora bot. Channels can be activated, described, and
  chosen as the incident-card channel, and Teams behaviour is an editable policy
  memory. Until the app is in the org catalog, setup offers a package to upload
  as a custom app.
- One routing pass per completed investigation covers every connected chat
  platform. With Slack and Teams both connected, that run reads both policies
  and posts where each one says to.

### Changed
- Slack and Teams share the channel and memory manage pages. A Slack-only org
  keeps the same Slack policy text and @mention behaviour.
- Post-investigation routing no longer depends on the Slack incident-card
  toggle. It runs once when Slack or Teams is connected, and a card refresh
  does not run it again.

## [1.5.9] - 2026-10-16

### Added
- Jira: automatic RCA starts only for a saved project and ticket type. Until a
  rule is saved, webhooks are ignored, including the previous hardcoded types
  (Bug, Incident, Problem, Defect, Production Issue). Rules are edited on the
  Jira connector page. Asking Aurora to investigate a specific ticket is
  unchanged, and commenting back stays a separate switch.

### Fixed
- SSH: managed SSH keys are visible to the rest of the org. List, rename, and
  private-key load follow the same org check as manual VMs, and terminal
  sessions mount those keys. Private-key load stays limited to `aurora_ssh`
  rows.
- Slack: replies mention the asker with Slack's `<@USERID>` token, so the
  mention notifies them. Aurora's own mention is stripped from the question;
  other people's mentions are kept.
- SSO: SAML login stores the member's first and last name. A `name` claim that
  is only the given name no longer hides the surname. A later login fills in a
  surname only when the stored name is that given name; any other stored name
  is left alone.

## [1.5.8] - 2026-10-15

### Added
- Models: Gemini 4 Argon (`gemini-4-argon`) in the Google and Vertex pickers.
  Introductory price is $2/$10 per 1M tokens through November 30, 2026.
- GCP: Ask-mode and agent investigations can query BigQuery. The read-only
  identity gets `bigquery.dataViewer` and `bigquery.jobUser` (existing OAuth
  connections are synced once), and `bq` receives the access token and project
  at exec time.

### Fixed
- GCP: `bq query` SELECTs are no longer a false-positive HITL when the org
  already allows `bq`. The command is gated as `bq`, not `gcloud bq`. Write
  SQL and mutating `bq` subcommands stay denied, and a token on the command
  is not logged.

## [1.5.7] - 2026-10-13

### Fixed
- Org: removing a member who had saved onboarding selections failed, because
  `onboarding_selections` has no `ON DELETE CASCADE`. Those rows are deleted
  with the other foreign-key cleanup before the user is removed.
- Actions and connectors: deleting a user left scheduled actions pointing at a
  missing owner, so later runs failed at session creation, and removed the
  connectors they had connected, so the rest of the org lost them. Both are
  reassigned to the oldest other admin before the user row is removed. A
  connector that admin already has is dropped instead of duplicated. The
  scheduler retries the same reassignment for owners who are already gone.
- Azure: `cloud_exec` prefixed every command with `az` before the org
  allowlist, so `kubectl logs` and `kubectl top` were checked as `az kubectl
  ...` and rejected even when the Observability Only template allows them.
  Standalone CLIs (`kubectl`, `oc`, `helm`, `terraform`, `gsutil`, `bq`) are
  now gated as written. Provider subcommands are still prefixed.

## [1.5.6] - 2026-10-08

### Added
- Auth: per-organization SAML 2.0 single sign-on (Entra ID, Okta, Google
  Workspace, Keycloak, or any SAML IdP). Admins configure it under
  Settings → Single Sign-On, verify their email domain with a DNS TXT record,
  and can optionally require SSO for verified-domain members (admins exempt).
  Domain verification is enforced only when `SSO_ENFORCE_DOMAIN_VERIFICATION`
  is `true`.
- Connectors: register a custom remote MCP server by name and URL. Auth
  (none, OAuth, or token) and transport are detected, tools are exposed to the
  agent, and tools not known to be read-only need confirmation in chat and are
  withheld from background RCA. Per-tool overrides are available.
- Hooks: `after_user_created` fires after password, GitHub, and admin signups
  so deployments can track new users without patching routes. Fails open.

### Fixed
- Cloudflare: firewall and rate limiting rules are read through the Rulesets
  API, since Cloudflare retired the old endpoints (`410 Gone`). Adds managed,
  redirect, cache, config, origin, and transform rules, covers every account
  the token can see, and reports totals when a list is truncated. Firewall
  rule output renames `filter_expression` to `expression`.

### Security
- Next.js 15.5.27 (cache poisoning and metadata route disclosure advisories).

## [1.5.5] - 2026-10-07

### Added
- Auth: users who forgot their password can request a 6-digit reset code by
  email and set a new one without an admin. Signup and reset code emails now
  say to check the spam folder.
- incident.io: when an alert-triggered RCA has no open incident to update
  (escalation-only alerts), Aurora posts the root cause as a note on the alert
  itself. Gated by the existing org-wide post-back toggle.

### Fixed
- Secrets backend: a Vault that was sealed, unreachable, or holding an expired
  token no longer stays marked unavailable until the process restarts. Failed
  init is retried, and credential errors name the secrets backend when that is
  the actual cause instead of the cloud provider.
- Slack: every background reply includes a link back to the Aurora session, and
  the link is kept when the message is trimmed to Slack's length limit.
- Slack: channel descriptions converge on a 15-minute backfill, so member
  channels past the per-pass enqueue cap become visible to agent routing
  without anyone reloading the Manage page.
- Jira: RCA comment-back is now an org setting, off until someone turns it on.
  Existing orgs stop posting on upgrade until they opt in on the connector
  page. Comment-only vs create-and-comment is unchanged once the switch is on.

### Security
- Closed open dependency and workflow alerts: Werkzeug 3.1.9, axios, and the
  remaining npm findings (postcss-selector-parser, tinypool, katex), plus
  replacing `wget` with pinned-protocol `curl` in image and linter builds.

### Added
- incident.io: completed RCAs are now posted back onto the incident itself as an
  incident update, so the summary rides incident.io's own notification flow
  (incident channel, followers, app notifications) instead of a separate Aurora
  ping. Alert-triggered RCAs resolve to the incident the alert is attached to;
  declined/merged/cancelled incidents are skipped, and several alerts of one
  group on one incident post only once. Gated by the existing org-wide post-back
  toggle. Replaces the previous polling task, which missed any RCA longer than
  ~6 minutes and skipped alert-triggered incidents entirely.

### Fixed
- AWS: `AssumeRole` no longer fails with `AccessDenied` for org members who
  hadn't run onboarding. AWS connectors are org-shared but ExternalIds are
  per-workspace, and every AssumeRole path read the ExternalId from the
  *caller's* workspace — minting a fresh random one as a side effect on a read
  path, so there was no missing-workspace error, just a secret no trust policy
  had ever seen. The ExternalId is now resolved read-only from the connection's
  own `workspace_id` and fails closed. Fixed in all three AssumeRole paths
  (single-account, multi-account fan-out, and `get_credentials_from_db`), and
  the `AccessDenied` message now names both possible causes.

## [1.5.3] - 2026-10-01

### Fixed
- Helm chart: `Chart.yaml` `appVersion` was left at `1.5.1` when 1.5.2 bumped the
  chart version. Because `image.tag` defaults to `appVersion`, **chart 1.5.2
  deployed 1.5.1 application images** — anyone who installed or upgraded to chart
  1.5.2 without pinning `image.tag` has been running 1.5.1 application code and
  should upgrade to 1.5.3. It silently omitted the five app-code fixes in the
  release, including the case-insensitive email login fix that prevented account
  lockout (#672). `version` and `appVersion` are now asserted equal in CI, so a
  chart-only bump can no longer ship a stale `appVersion`.
- Helm chart: `helm upgrade --reuse-values` no longer fails to render with
  "Postgres connection budget ... but the in-cluster Postgres allows 100". The
  connection-budget guard added in 1.5.2 read `services.postgres.maxConnections`,
  whose new default of 300 lived only in `values.yaml` — and `--reuse-values`
  skips new chart defaults, so it arrived unset and the guard compared against the
  hardcoded fallback of 100. The default is now inline in the
  `aurora.postgresMaxConnections` helper, matching the existing `aurora.minioImage`
  pattern. Only affected in-cluster Postgres (`services.postgres.enabled: true`).

## [1.5.2] - 2026-09-30

### Fixed
- Helm chart: in-cluster MinIO no longer fails with `ImagePullBackOff`. `minio/minio`
  and `minio/mc` were deleted from Docker Hub in September 2026, so the chart now uses
  [`pgsty/silo`](https://github.com/pgsty/silo) (digest-pinned) — a maintained fork
  with the same on-disk format, so existing volumes need no migration. The
  bucket-creation hook moved to `amazon/aws-cli` and can now recover on upgrade.

## [1.1.1] - 2026-03-06

### Fixed
- Slack environment variable raising a ValueError

## [1.1.0] - 2026-03-06

### Added
- SharePoint connector
- BigPanda connector
- CloudBees connector
- ThousandEyes connector
- Jenkins connector
- Bitbucket Cloud connector with agent tools (human approval for destructive actions)
- Dynatrace connector
- Coroot connector
- AWS multi-account STS AssumeRole support
- Postmortem generation (backend and frontend)
- VM deployment guide

### Changed
- Slack, Bitbucket, Confluence, BigPanda, and ThousandEyes connectors enabled by default
- Dynatrace promoted out of feature flag

### Fixed
- Dynatrace authentication
- Summary model name resolution
- 30 GitHub security alerts resolved
- Dependency updates (minimatch, pip packages)

## [1.0.1] - 2026-01-22

Initial open source release.

[1.1.1]: https://github.com/Arvo-AI/aurora/releases/tag/v1.1.1
[1.1.0]: https://github.com/Arvo-AI/aurora/releases/tag/v1.1.0
[1.0.1]: https://github.com/Arvo-AI/aurora/releases/tag/v1.0.1
