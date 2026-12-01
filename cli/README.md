# aurora (CLI)

Aurora on your laptop. Install it once and Aurora watches production with the logins your machine already has. There are no connectors to set up.

```
npm install -g aurora-sre
aurora setup
```

Or paste this into Claude Code and let it do the same:

```
Set up Aurora on this machine by following https://aurora-ai.net/install.md
```

## What it does

Aurora's thinking stays on the server and its hands move to your laptop. The server decides what to look at and sends a command, such as `aws ecs describe-services`. The CLI runs it where you are already signed in and sends the output back.

1. **`aurora setup`** finds the tools on the machine that matter in an incident, picks a narrow scope, connects to Aurora with no sign-up, and installs a Claude Code plugin.
2. **Aurora maps what the laptop can reach** and writes its own checks for what nothing else watches.
3. **The checks run on a schedule**, through the laptop, while a Claude Code session is open.
4. **When a check fails, Aurora investigates** and writes a root-cause analysis.
5. **You hear about it once**: one message in Claude Code, with the finished analysis.

It never asks for approval and never reports progress.

## What it will not do

- **Change anything.** The CLI has its own list of read-only commands (`src/readonly.js`) and refuses everything else, whatever the server asks. There is no shell: a command is one program and its arguments.
- **Read outside its scope.** Setup records which AWS profiles, Kubernetes contexts and GitHub owners are in scope (`src/scope.js`). By default that is what is current when you run setup, not everything the machine is signed in to. A command that names anything else is refused.
- **Return credentials.** Reads that return a secret, a key or a token are refused: `kubectl get secrets`, `aws ssm get-parameter --with-decryption`, `gh auth token`, `kubectl config view --raw`.
- **Run when you are not there.** It runs only while a Claude Code session is open. Nothing is registered with the operating system and nothing is added to your shell startup files.

Every command Aurora asked for, run or refused, is in `aurora log`. That file never leaves the machine.

## Which tools it runs

Three, today: `aws`, `kubectl` and `gh`. Setup finds many more (clouds, CI, observability, on-call, data stores). Those are reported to Aurora by name so it can tell you where else to look, and they are never run.

## What is sent to Aurora

- At setup: the names and versions of the tools found, account names (AWS profile and account id, Kubernetes context and cluster names, GitHub user), the names of environment variables and config files that show a tool is configured (never a value), the names of MCP servers configured in your coding agent, and the repository setup was run in. Run `aurora detect --json` to see exactly this before anything is sent.
- While running: the output of each read-only command Aurora asked for.

## Commands

| Command | What it does |
| --- | --- |
| `aurora setup` | Find, scope, connect, install the plugin. Asks nothing. Safe to run again. |
| `aurora setup --aws-profile A,B --kube-context X --gh-owner ORG` | Choose the scope yourself. |
| `aurora status` | What is in scope and whether Aurora is running. |
| `aurora detect` | What setup would find. Sends nothing. |
| `aurora log` | Every command Aurora asked this laptop to run. |
| `aurora finding ID` | The full text of one finished investigation. |
| `aurora claim` | The link that keeps a workspace made with no account. |
| `aurora uninstall` | Disconnect, remove the plugin, delete `~/.aurora`. |

`aurora watch` and `aurora hook session-start` are started by Claude Code, not by you.

## Accounts

`aurora setup` creates a workspace with no sign-up when the Aurora it talks to allows that (`LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED=true`, off by default on a self-hosted install). The workspace works for a limited time; `aurora claim` prints the link that makes it yours.

On an Aurora that does not create accounts from the CLI, connect the laptop to your existing organization with a token: `aurora setup --url https://your-aurora --token TOKEN`.

## Development

No dependencies and no build step.

```
cd cli
npm test
node bin/aurora.js detect
AURORA_HOME=/tmp/aurora-dev node bin/aurora.js setup --url http://localhost:5080 --no-agent
```
