---
sidebar_position: 3
---

# Laptop CLI

The `aurora` CLI lets Aurora watch production through an engineer's laptop, with the logins that laptop already has. An organization that installs it needs no connectors.

## How it works

Aurora's server decides what to look at and sends a read-only command. The CLI on the laptop runs it with the engineer's own `aws`, `kubectl` or `gh` login and returns the output. Aurora holds no credential for that organization.

1. `aurora setup` finds the incident-relevant tools on the machine, records a narrow scope, connects to Aurora, and connects Aurora to the coding agents on the machine.
2. Aurora maps what the laptop can reach, then runs the Monitoring Coverage Scan and writes checks for what nothing else watches.
3. The checks run on their schedule while a coding-agent session is open on a connected laptop. With every laptop closed, laptop checks are skipped, not failed.
4. When a check fails, Aurora investigates. The finished root-cause analysis is delivered once. In Claude Code, Claude says so the moment it is ready. In any other agent, a desktop notification appears and the agent tells you at your next message.

## Install

Paste this into your coding agent:

```
Set up Aurora on this machine by following https://aurora-ai.net/install.md
```

On a self-hosted install the same file is served by your own frontend at `/install.md`.

Or run it yourself:

```bash
npm install -g aurora-sre
aurora setup
```

With no Node or npm on the machine (macOS and Linux):

```bash
curl -fsSL https://aurora-ai.net/install.sh | sh
aurora setup
```

The script installs into `~/.aurora-cli`, with its own copy of Node when the machine has none, and links `aurora` into a folder already on your PATH. It never uses sudo and edits no shell profile. On a self-hosted install the same script is served by your own frontend at `/install.sh`; then run `aurora setup --url https://YOUR-AURORA`.

## What is enforced, and where

| Rule | Server | Laptop |
| --- | --- | --- |
| Only reads are sent or run, in every mode | `server/services/laptop/readonly.py` | `cli/src/readonly.js` |
| One program, no shell, no pipes | yes | yes |
| Only `aws`, `kubectl` and `gh` | yes | yes |
| No flag that redirects the login (`--endpoint-url`, `--kubeconfig`, `--as`, ...) | yes | yes |
| No read that returns a credential | yes | yes |
| Only the profiles, contexts and GitHub owners in scope | routing only | enforced |
| Org command policy and the safety judge | yes | not applicable |

The two lists are separate on purpose. The laptop does not trust the server: a command has to pass both.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `LAPTOP_RUNNER_ENABLED` | `true` | `false` removes the CLI endpoints and the agent's laptop tools. |
| `LAPTOP_ANONYMOUS_ACCOUNTS_ENABLED` | `false` | Lets `aurora setup` create a workspace with no sign-up, to be claimed later. It is a public endpoint that creates accounts. |
| `LAPTOP_UNCLAIMED_TTL_HOURS` | `72` | How long an unclaimed workspace keeps working. |
| `LAPTOP_MAX_NEW_ACCOUNTS_PER_HOUR` | `50` | How many workspaces the whole install creates with no sign-up in one hour. Past it, `aurora setup` is told to try again later or to use a token. |
| `LAPTOP_MAX_DISPATCHES` | `16` | How many commands may be waiting on laptops at once, across the install. |

With anonymous accounts off, a laptop joins an existing organization with a token: `POST /api/laptops` (needs `connectors:write`) returns the `aurora setup --token ...` command.

## Claiming a workspace

`aurora claim` prints a link. The person who opens it while signed in takes the workspace over:

- If their organization is new and holds nothing, they join the laptop's workspace and keep what Aurora has already learned there.
- If their organization is already in use, the laptop moves into it and Aurora maps it again from there.

## Limits

- Three programs run today. Other tools the CLI finds are reported and never run.
- Checks and investigations that need the laptop run only while a session is open on one.
- Any coding agent that can start an MCP server works: Aurora is one MCP server, `aurora-laptop`, that the agent starts and stops with each session. `aurora setup` connects Claude Code, Codex, Cursor, opencode, Gemini CLI, GitHub Copilot CLI and Amp when they are installed, and `aurora mcp-config` prints the entry for any other. Claude Code, Codex, opencode and T3 Code (through its Codex) were run on a real install. Gemini CLI, Copilot CLI and Amp use the command from each vendor's documentation.
- The workspace token is kept in the operating system's keychain, not in `~/.aurora/config.json`.
- Only Claude Code can be told about a finding with nobody typing. Elsewhere the laptop shows a desktop notification.
