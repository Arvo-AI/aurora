# aurora (CLI)

Aurora on your laptop. Install it once and Aurora watches production with the logins your machine already has. There are no connectors to set up.

```
npm install -g aurora-sre
aurora setup
```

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

## What it will not do

- **Change anything.** The CLI has its own list of read-only commands (`src/readonly.js`) and refuses everything else, whatever the server asks. There is no shell: a command is one program and its arguments.
- **Read outside its scope.** Setup records which AWS profiles, Kubernetes contexts and GitHub owners are in scope (`src/scope.js`). By default that is what is current when you run setup, not everything the machine is signed in to. A command that names anything else is refused.
- **Return credentials.** Reads that return a secret, a key or a token are refused: `kubectl get secrets`, `aws ssm get-parameter --with-decryption`, `gh auth token`, `kubectl config view --raw`.
- **Run when you are not there.** It runs only while a coding-agent session is open. Nothing is registered with the operating system and nothing is added to your shell startup files.

Every command Aurora asked for, run or refused, is in `aurora log`. That file never leaves the machine.

## Which tools it runs

Three, today: `aws`, `kubectl` and `gh`. Setup finds many more (clouds, CI, observability, on-call, data stores). Those are reported to Aurora by name so it can tell you where else to look, and they are never run.

## Where the token is

In the operating system's keychain (macOS Keychain, or libsecret on Linux), not in a file. `~/.aurora/config.json` holds the scope and the address and says only that the token is in the keychain. A coding agent reads files freely, and a harness will give it a whole folder when asked, so a token in that file would be one read away from a model that was only looking at Aurora's state.

This removes the accident, not a deliberate act: anything running as you can ask the keychain. Where there is no keychain, or it refuses, the token stays in `config.json` with owner-only permissions. `AURORA_TOKEN_STORE=file` forces that. The Linux path is written from the `secret-tool` manual and has not been run by us.

## What is sent to Aurora

- At setup: the names and versions of the tools found, account names (AWS profile and account id, Kubernetes context and cluster names, GitHub user), the names of environment variables and config files that show a tool is configured (never a value), the names of MCP servers configured in your coding agent, and the repository setup was run in. Run `aurora detect --json` to see exactly this before anything is sent.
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
| `aurora claim` | The link that keeps a workspace made with no account. |
| `aurora uninstall` | Disconnect, take Aurora out of your coding agents, delete `~/.aurora`. |
| `aurora mcp-config` | The one entry that connects a coding agent setup did not find. |

`aurora mcp`, `aurora watch` and `aurora hook session-start` are started by your coding agent, not by you.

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
