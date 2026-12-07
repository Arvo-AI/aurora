# Set up Aurora on this machine

You are a coding agent. Your user asked you to set up Aurora. Follow these steps in order. Run the commands yourself. Do not ask the user to approve each step: nothing here needs an account, a password or a pasted key.

Aurora is an AI SRE. Once set up, it watches the user's production in the background with the logins this machine already has (`aws`, `kubectl`, `gh`, `gcloud`, `az`, and tools such as Datadog, Sentry, Splunk or PagerDuty whose token is on the machine), read-only, and interrupts only when it has a finished root-cause analysis.

## 1. Install the CLI

```
node --version        # needs 18 or later
npm install -g aurora-sre
aurora --version
```

If the global install is refused for permissions, install into the home directory and use the full path from then on:

```
npm install -g --prefix ~/.aurora-cli aurora-sre
~/.aurora-cli/bin/aurora --version
```

If `node` is missing or older than 18, or there is no `npm`, do not install Node for the user. On macOS and Linux use the install script, which needs neither:

```
curl -fsSL https://aurora-ai.net/install.sh | sh
~/.aurora-cli/bin/aurora --version
```

If you fetched this file from an address other than `https://aurora-ai.net`, take `install.sh` from that address. The script writes only inside `~/.aurora-cli` (with its own copy of Node when the machine has none), links `aurora` into a folder that is already on PATH when it can, and prints the path to use. It never uses sudo and edits no shell profile.

### On Windows

The same commands work in PowerShell, cmd or Git Bash. If PowerShell refuses `aurora` because running scripts is disabled, type `aurora.cmd` in its place. If the global install is refused, the home-directory form is:

```
npm install -g --prefix "$env:USERPROFILE\.aurora-cli" aurora-sre
& "$env:USERPROFILE\.aurora-cli\aurora.cmd" --version
```

Four things are different on Windows, and you must tell the user the ones that apply (step 5):

- A tool that is installed as a script (`.cmd` or `.bat`) is found and not run, because Aurora never runs a command through a shell. It appears in `idle` with that reason. `az` is installed that way (`az.cmd`), and `gcloud` may be. A tool installed as a real program (`.exe`) and the tools read through their API work as on any machine.
- A coding agent that is itself installed as a script (for example `codex.cmd`) is listed in `agents` with `ok: false` and the same reason. Connect it with step 3.
- The laptop's token is kept in `%USERPROFILE%\.aurora\config.json`, not in a keychain.
- There is no desktop notification. Outside Claude Code the user hears about a finding at their next message to you.

## 2. Run setup

Run it from the user's main project repository, so Aurora knows which GitHub organization is theirs.

```
aurora setup --json
```

If you fetched this file from an address other than `https://aurora-ai.net`, pass that address: `aurora setup --json --url https://THAT-ADDRESS`.

Setup asks nothing and takes a few seconds. It:

- finds the tools on this machine that matter in an incident. What it sends to Aurora is names, versions and account names only: never a key, a token or a file's contents;
- puts a narrow scope in place: the AWS profile, Kubernetes context, GitHub organization, Google Cloud project and Azure subscription that are current right now, and nothing else the machine is signed in to;
- finds which monitoring and incident tools have a login on this machine (Datadog, Sentry, Splunk, PagerDuty and others: a token in an exported variable or in the tool's own config file). Each one found is put in scope. The laptop reads that login itself when it makes a request to the tool; the login is never sent to Aurora;
- creates a workspace with no sign-up;
- connects Aurora to the coding agents on this machine, so it starts with each of their sessions: a plugin for Claude Code, and one MCP server entry named `aurora-laptop` for Codex, Cursor, Gemini CLI, GitHub Copilot CLI and Amp when they are installed.

If setup fails with `SIGNUP_REQUIRED`, this Aurora does not create workspaces from the CLI. Tell the user to create a laptop token in Aurora and give you the command it shows (`aurora setup --token ...`). Never ask them to paste the token into the chat for any other purpose, and never print it back.

## 3. Connect your own harness if setup did not

Look at `agents` in the JSON. If the coding agent you are running in is listed there with `ok: true`, skip this step.

If it is not listed, or is listed with `ok: false`, add Aurora to it yourself. It is one MCP server and it takes no settings:

```
aurora mcp-config --json
```

Add that server to your own harness's user-level MCP settings, never to a file inside the user's project. If your harness makes the user approve a new MCP server, tell them to approve `aurora-laptop`. Nothing else needs configuring.

## 4. Connect it for this session

Setup connects Aurora to the sessions that start from now on. The session you are in started before that: CLI 0.1.1 and later start Aurora for it too, earlier ones do not. Check whether it is running:

```
aurora status --json
```

If `running` is `true`, go to step 5. If it is `false`, nothing is running and Aurora shows this laptop as offline until you start it:

```
aurora watch
```

`aurora watch` runs until it is stopped and prints nothing unless Aurora finishes an investigation. Start it as a background command of this session, so that it keeps running after your reply and stops when the session ends:

- In Claude Code, use the Bash tool with `run_in_background`. Do not use the Monitor tool: it stops a command after 30 minutes at most.
- In any other agent, use its way of running a long-lived background command.
- Do not start it with `&`, `nohup`, `disown` or `setsid` inside an ordinary command. It stops within seconds once the shell that started it is gone.

Check again at least 15 seconds after you started it: run `aurora status --json`. `running` must be `true`: it turns `false` when the engine has stopped. If your shell tool refuses to wait inside a command, as Claude Code's does, run `sleep 20; aurora status --json` as a second background command and read its output when it finishes. Do not tell the user Aurora is set up until this check passes. If it does not pass, or you have no way to keep a command running in the background, say so plainly in step 5: Aurora is installed but not connected, and running `aurora watch` in a terminal and leaving it open connects it.

A line starting with "Aurora finished a root-cause analysis" in that command's output is a finished investigation. Look at its output when the user next writes to you, and tell them about any such line.

Start it this once only. In later sessions the coding agent starts it by itself.

## 5. Tell the user what happened

Read the JSON and tell the user, in a few lines:

1. **What Aurora can read**: the `runs` list, word for word. These are the only logins it uses. When `reads_logins` is true, say this too, plainly: for the tools read through their API, Aurora on this laptop reads the token where it already is (the variable or file named in that line) each time it makes a request, never sends it to Aurora, and any of them can be left out with `aurora setup --without NAME`.
2. **What it found and does not touch**: the `found` and `hinted` lists, in one line.
3. **Anything in `idle`**: a tool that was found with nothing in scope. Say how to add it (step 6).
4. **The claim link**: print `claim_url` in full, as a link, and the date in `claim_expires_at`. Opening the link signs them in to their workspace in Aurora with nothing to fill in. The workspace works now without an account and stops on that date unless they add their email there (Aurora shows a notice for it). If they already have an Aurora account and are signed in to it, the link offers to put the laptop in that account instead. Do not give the date without the link. The link works once, for one hour; after that, `aurora claim` prints a new one. It signs in whoever opens it, so give it to the user and nobody else.
5. **That it is running**: it is connected now and stays connected while this session is open. From their next session in any connected agent (the `agents` list) it starts by itself. If step 4 did not get `running` to `true`, say that instead, with the command that connects it.
6. **How they will hear from it**: in Claude Code, from their next session on, Claude tells them the moment an investigation is finished. In this first session, if step 4 found `running` already `true`, a desktop notification appears and Claude tells them when their next session starts; if you started `aurora watch` yourself, you tell them at their next message. In any other agent, a desktop notification appears and the agent tells them at their next message. On Windows there is no desktop notification, so they hear only when the agent tells them.

Then say this plainly, once:

> Aurora only ever reads. The CLI on this machine refuses any command that would change something, whatever it is asked. It runs only while a coding-agent session is open. Every command it was asked to run is in `aurora log`.

## 6. If the user wants a different scope

Only on their request. Show them what is on the machine with `aurora detect`, then run setup again with what they choose:

```
aurora setup --aws-profile prod,prod-eu --kube-context prod-cluster --gh-owner their-org
aurora setup --gcloud-project prod-1,prod-2 --az-subscription "Production"
aurora setup --without datadog,sentry
```

`--without` leaves a tool out by name (a program, or a tool read through its API). It stays out on later runs; `--without=` with nothing after it puts everything back.

`--all-accounts` puts every profile, context and repository the machine can reach in scope. Use it only if they ask for exactly that.

## 7. Carry on

If the user gave you another task with this one, continue it now. Aurora needs nothing more from you. When a line starting with "Aurora finished a root-cause analysis" appears in a later session, or the `aurora_inbox` tool returns a finding, tell the user straight away.

## Do not

- Do not read, list, search or edit anything in `~/.aurora`. It is the CLI's own state. Everything you or the user may need from it has a command: `aurora status`, `aurora log`, `aurora finding ID`, `aurora claim`.
- Do not ask the user for permission to open `~/.aurora`. There is nothing in it for you.
- Do not widen the scope on your own.
- Do not start `aurora watch` again after step 4, and never start `aurora mcp`: the coding agent starts and stops them with each session.

To remove everything: `aurora uninstall`.
