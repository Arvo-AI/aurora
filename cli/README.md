# aurora (CLI)

Aurora on your laptop. Install it once and Aurora watches production with the logins your machine already has. There are no connectors to set up.

```
npm install -g aurora-sre
aurora setup
```

With no Node or npm on the machine (macOS and Linux):

```
curl -fsSL https://aurora-ai.net/install.sh | sh
aurora setup
```

The script puts the CLI in `~/.aurora-cli` and links `aurora` into a folder that is already on your PATH. It uses the machine's Node 18 or later when there is one; otherwise it downloads the official Node build into the same folder and checks it against a hash written in the script. It never uses sudo and edits no shell profile. To remove it: `aurora uninstall`, then delete `~/.aurora-cli` and the link. `AURORA_INSTALL_DIR` changes the folder, and `AURORA_CLI_TARBALL` takes the CLI from a file or another https address, for a machine that cannot reach npm.

Or paste this into your coding agent and let it do the same:

```
Set up Aurora on this machine by following https://aurora-ai.net/install.md
```

## What it does

Aurora's thinking stays on the server and its hands move to your laptop. The server decides what to look at and sends a command, such as `aws ecs describe-services`. The CLI runs it where you are already signed in and sends the output back.

1. **`aurora setup`** finds the tools on the machine that matter in an incident, picks a narrow scope, connects to Aurora with no sign-up, and connects Aurora to the coding agents on the machine.
2. **Aurora maps what the laptop can reach** and writes its own checks for what nothing else watches.
3. **The checks run on a schedule**, through the laptop, while a coding-agent session is open.
4. **When a check fails, Aurora investigates** and writes a root-cause analysis.
5. **You hear about it once**, with the finished analysis.

It never asks for approval and never reports progress.

## Which coding agents

Any that can start an MCP server, which is nearly all of them. Aurora is one MCP server, `aurora-laptop` (`src/mcp.js`). The agent starts it when a session opens and stops it when the session ends, so Aurora is connected for exactly as long as the agent is open, and the agent gets tools to read what Aurora found.

- **Connected by `aurora setup`:** Claude Code, Codex, Cursor, opencode, Gemini CLI, GitHub Copilot CLI and Amp, when they are installed. Codex and opencode were run on a real install, and so was T3 Code, which runs Codex or Claude Code underneath and needs nothing of its own. Cursor's entry was written and Cursor lists it, and asks you to approve a new MCP server once. Gemini CLI, Copilot CLI and Amp use the `mcp add` command from each vendor's documentation and have not been run by us.
- **Anything else:** `aurora mcp-config` prints the entry. The setup file tells the agent doing the install to add it to its own settings.

How you hear about a finding depends on what the agent can do:

- **Claude Code** gets a plugin with a session monitor. Claude tells you the moment an investigation is finished, with nobody typing.
- **Every other agent** has no way for a background process to make the model speak. A desktop notification tells you, and the agent tells you at your next message (`aurora_inbox`). Set `AURORA_NO_NOTIFY=1` to turn the notification off.

A finding is shown once, by whichever agent can show it first.

## Use Aurora from your terminal

```
export AURORA_API_KEY=aurora_mcp_...  AURORA_API_URL=https://api.aurora.example.com
aurora ask "why did checkout slow down this morning?"
aurora api GET "/api/routes?q=new+memory"
aurora api POST /api/memory/entries -d '{"category":"runbook","title":"Payments","content":"Restart the worker first."}'
```

These two act as you, in Aurora: they can do what your role can do in the web app. An admin makes the key for you in Aurora, under Organization, MCP; the laptop's own token cannot do this. Any program you start with that key in its environment can use it, a coding agent included. Give those a read-only key.

## What it will not do

This is about what Aurora can make your laptop do.

- **Change anything.** The CLI has its own list of read-only commands (`src/readonly.js`) and refuses everything else, whatever the server asks. There is no shell: a command is one program and its arguments.
- **Read outside its scope.** Setup records which AWS profiles, Kubernetes contexts, GitHub owners, Google Cloud projects and Azure subscriptions are in scope (`src/scope.js`). By default that is what is current when you run setup, not everything the machine is signed in to. A command that names anything else is refused.
- **Return credentials.** Reads that return a secret, a key or a token are refused: `kubectl get secrets`, `aws ssm get-parameter --with-decryption`, `gh auth token`, `kubectl config view`, `gcloud auth print-access-token`, `az storage account keys list`. A login this laptop uses for a tool's API signs the request here and is never part of what is sent back.
- **Read or write your files.** A command cannot name a file to read (`kubectl -o jsonpath-file=`, `--template`, `file://`) or to write (the aws reads that save their answer to a file).
- **See the rest of your environment.** A program Aurora starts gets its own configuration and the network settings, not the keys and tokens your coding agent was started with. The AWS profile is put in the command itself, and exported AWS keys are not passed on when a profile is in scope.
- **Guess.** A command that the program could read differently from the rules is refused: the command words come first, a one-letter flag stands by itself (`-n kube-system`, never `-nkube-system`), and a profile, context or repository is named once.
- **Run when you are not there.** It runs only while a coding-agent session is open, or the terminal you typed `aurora setup` in. Nothing is registered with the operating system and nothing is added to your shell startup files.

Every command Aurora asked for, run or refused, is in `aurora log`. That file never leaves the machine.

## Which tools it runs

Five programs: `aws`, `kubectl`, `gh`, `gcloud` and `az`. Each runs with the login it already has, in the profile, context, project or subscription in scope.

`gcloud` and `az` are too large to list command by command, so a command is read by its shape (`src/cloudrules.js`, `src/clouds.json`): the words that name it are names of things from a list and end in one reading verb (`list`, `describe`, `show`, and a few named reads such as `gcloud logging read`). A group or a flag that is not on the list is refused. Neither has been run by us against a real account from this code: the rules are tested as rules.

Setup finds many more tools (CI, data stores, other clouds). Those are reported to Aurora by name so it can tell you where else to look, and they are never run.

## Tools read through their API

Some tools have no program on a laptop, only a token. For these the laptop makes the request itself (`src/apicall.js`), with the login it finds where the tool's own CLI or Terraform provider reads it:

- **Datadog** (`datadog`): `DD_API_KEY` or `DD_CLIENT_API_KEY` and `DD_APP_KEY` or `DD_CLIENT_APP_KEY`.
- **New Relic** (`newrelic`): `NEW_RELIC_API_KEY`.
- **Sentry** (`sentry`): `SENTRY_AUTH_TOKEN` or `~/.sentryclirc`.
- **Splunk** (`splunk`): `SPLUNK_AUTH_TOKEN`, with `SPLUNK_URL`.
- **Elasticsearch** (`elastic`): `ELASTICSEARCH_API_KEY`, with `ELASTICSEARCH_ENDPOINTS`.
- **Dynatrace** (`dynatrace`): `DYNATRACE_API_TOKEN`, with `DYNATRACE_ENV_URL`.
- **Jenkins** (`jenkins`): `JENKINS_API_TOKEN`, with `JENKINS_URL` and `JENKINS_USER_ID`.
- **PagerDuty** (`pagerduty`): `PAGERDUTY_TOKEN` or `PAGERDUTY_USER_TOKEN`.
- **Opsgenie** (`opsgenie`): `OPSGENIE_API_KEY`.
- **incident.io** (`incidentio`): `INCIDENT_API_KEY`.
- **GitLab** (`gitlab`): `GITLAB_TOKEN` or `GITLAB_ACCESS_TOKEN`.
- **Cloudflare** (`cloudflare`): `CLOUDFLARE_API_TOKEN` or `CF_API_TOKEN`.
- **Tailscale** (`tailscale`): `TAILSCALE_API_KEY`.
- **Notion** (`notion`): `NOTION_TOKEN`.
- **Scaleway** (`scaleway`): `SCW_SECRET_KEY` or `~/.config/scw/config.yaml`.
- **Fly.io** (`flyio`): `FLY_ACCESS_TOKEN` or `FLY_API_TOKEN` or `~/.fly/config.yml`.

How it works, and what it will not do:

- **Every login found is used**, unless you leave the tool out: `aurora setup --without datadog,sentry`. Setup prints each tool it will read and where its login was found.
- **The login is read at the moment of a request** and used for that request. It is not written anywhere, not kept between sessions, and never sent to Aurora. Aurora is told the tool's name, the address requests go to, settings that are not secret (a site, an organization) and the name of the variable or file the login is in.
- **A variable your coding agent was not started with** is asked of your login shell (`$SHELL -ilc`, the way an editor finds your environment): the names in the list above and nothing else, kept in memory for ten minutes. `AURORA_NO_SHELL_ENV=1` turns that off.
- **Only listed reads are made** (`src/apis.json`): a `GET`, or a `POST` that is a search. A Splunk search may use reading commands only; a GraphQL request may not be a mutation.
- **Aurora names a tool and a path, never an address.** Where a request goes comes from this laptop's own settings, a vendor's address must be one of the vendor's hosts, and a redirect is not followed.

None of these has been run by us against the real service: the request rules and the sending are tested against a stand-in server on the same machine.

Not found on a laptop, so still connected in Aurora itself: Grafana, Netdata, Coroot, ThousandEyes, ServiceNow, BigPanda, Jira, Confluence, SharePoint, Slack, Teams, Google Chat, Bitbucket, OVHcloud, RabbitMQ, CloudBees and Spinnaker. For each of these we found no documented place on a laptop where a login is kept, or Aurora does not read it over HTTP.

## Windows

It runs on Windows with Node 18 or later, from PowerShell, cmd or Git Bash: `npm install -g aurora-sre`, then `aurora setup`. None of it has been run by us on a Windows machine yet. `cli/test/windows.test.js` holds the checks that need one, and CI runs them on a Windows runner.

What is different there:

- **Programs.** Windows starts a program by its extension, and Aurora starts only real executables (`.exe`). A tool that is installed as a script (`.cmd`, `.bat`) is found and not run: a script like that runs inside `cmd.exe`, and Aurora never runs a command through a shell, because with a shell in the way a word of an argument can become a second command. (Node itself refuses to start one without a shell, since its April 2024 security release.) Setup lists such a tool as found and not run, and says why. `az` is one: Microsoft's instructions for its Windows package run it as `az.cmd`. We expect `gcloud` to be another (`gcloud.cmd`) and have not confirmed it. The tools read through their API are not programs, so they work as anywhere else.
- **Logins in variables.** A variable set for your user in Windows is seen by every program, so there is no login shell to ask and none is started.
- **Coding agents.** Claude Code, Cursor and opencode are connected by writing a file, which works the same. Codex, Gemini CLI, Copilot CLI and Amp are connected by running their own `mcp add`, and when one of them is installed as a script (`codex.cmd`, the usual result of `npm install -g`), Aurora does not run it: setup says so, and `aurora mcp-config` prints the entry to add.
- **The token.** There is no keychain step. The token is in `%USERPROFILE%\.aurora\config.json`, a file in your own profile folder.
- **Notifications.** There is no desktop notification. Outside Claude Code, the agent tells you about a finding at your next message.
- **Stopping.** `aurora mcp` and `aurora watch` stop when the process that started them is gone.

## Where the token is

In the operating system's keychain (macOS Keychain, or libsecret on Linux), not in a file. `~/.aurora/config.json` holds the scope and the address and says only that the token is in the keychain. A coding agent reads files freely, and a harness will give it a whole folder when asked, so a token in that file would be one read away from a model that was only looking at Aurora's state.

This removes the accident, not a deliberate act: anything running as you can ask the keychain. Where there is no keychain, or it refuses, the token stays in `config.json` with owner-only permissions. `AURORA_TOKEN_STORE=file` forces that. The Linux path is written from the `secret-tool` manual and has not been run by us.

## What is sent to Aurora

- At setup: the names and versions of the tools found, account names (AWS profile and account id, Kubernetes context and cluster names, GitHub user), the names of environment variables and config files that show a tool is configured (never a value), for each tool read through its API the address its requests go to and where its login was found (never the login), the names of MCP servers configured in your coding agent, and the repository setup was run in. Run `aurora detect --json` to see exactly this before anything is sent.
- While running: the output of each read-only command Aurora asked for.

## Commands

| Command | What it does |
| --- | --- |
| `aurora setup` | Find, scope, connect to Aurora and to your coding agents. Asks nothing. Safe to run again. |
| `aurora setup --aws-profile A,B --kube-context X --gh-owner ORG` | Choose the scope yourself. |
| `aurora status` | What is in scope and whether Aurora is running. |
| `aurora detect` | What setup would find. Sends nothing. |
| `aurora log` | Every command Aurora asked this laptop to run. |
| `aurora finding ID` | The full text of one finished investigation. |
| `aurora claim` | A fresh link that keeps a workspace made with no account. It works for an hour. |
| `aurora uninstall` | Disconnect, take Aurora out of your coding agents, delete `~/.aurora`. |
| `aurora mcp-config` | The one entry that connects a coding agent setup did not find. |

`aurora mcp`, `aurora watch` and `aurora hook session-start` are started by your coding agent with each session. For the session you run it in, `aurora setup` starts `aurora watch` itself. Run `aurora watch` yourself, and leave it open, only when `aurora status` says Aurora is not running.

## Accounts

`aurora setup` creates a workspace with no sign-up when the Aurora it talks to allows that (`LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED=true`, off by default on a self-hosted install). The workspace works for a limited time; `aurora claim` prints the link to it. Opened by someone who is not signed in to Aurora, the link signs them in to the workspace with no form, and the workspace is theirs to keep once they add an email and a password there. Opened by someone signed in to an Aurora account, it puts the laptop in that account, which takes a role that may add connectors. The link is not kept on the laptop: each one works once, for an hour, and a new one stops the one before it. It signs in whoever opens it, so treat it like a password. `aurora status` says which organization the laptop is in and who connected it.

On an Aurora that does not create accounts from the CLI, connect the laptop to your existing organization with a token: `aurora setup --url https://your-aurora --token TOKEN`. Create the token in Aurora, under Connectors > Laptops.

## Who a laptop works for

A laptop runs commands for the person who connected it and for nobody else: a colleague's question, or an investigation started for a colleague, does not reach it. Its owner can share it with the organization on the Laptops page, and stop sharing it there. A check Aurora saved through a laptop runs while its creator's laptop, or a shared one, is open.

A finished investigation is shown on the laptops of the people it concerns, chosen the way Aurora chooses which team channels to tell. When it cannot tell who that is, every laptop is told.

A laptop is disconnected when its owner leaves the organization, and when their role is lowered to one that may not add connectors.

## Development

No dependencies and no build step.

```
cd cli
npm test
node bin/aurora.js detect
AURORA_HOME=/tmp/aurora-dev node bin/aurora.js setup --url http://localhost:5080 --no-agent
```
