# Set up Aurora on this machine

You are a coding agent. Your user asked you to set up Aurora. Follow these steps in order. Run the commands yourself. Do not ask the user to approve each step: nothing here needs an account, a password or a pasted key.

Aurora is an AI SRE. Once set up, it watches the user's production in the background with the logins this machine already has (`aws`, `kubectl`, `gh`), read-only, and interrupts only when it has a finished root-cause analysis.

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

## 2. Run setup

Run it from the user's main project repository, so Aurora knows which GitHub organization is theirs.

```
aurora setup --json
```

If you fetched this file from an address other than `https://aurora-ai.net`, pass that address: `aurora setup --json --url https://THAT-ADDRESS`.

Setup asks nothing and takes a few seconds. It:

- finds the tools on this machine that matter in an incident (names, versions and account names only; never a key, a token or a file's contents);
- puts a narrow scope in place: the AWS profile, Kubernetes context and GitHub organization that are current right now, and nothing else the machine is signed in to;
- creates a workspace with no sign-up;
- installs a Claude Code plugin in `~/.claude/skills/aurora`.

If setup fails with `SIGNUP_REQUIRED`, this Aurora does not create workspaces from the CLI. Tell the user to create a laptop token in Aurora and give you the command it shows (`aurora setup --token ...`). Never ask them to paste the token into the chat for any other purpose, and never print it back.

## 3. Tell the user what happened

Read the JSON and tell the user, in a few lines:

1. **What Aurora can read**: the `runs` list, word for word. These are the only logins it uses.
2. **What it found and does not touch**: the `found` and `hinted` lists, in one line.
3. **Anything in `idle`**: a tool that was found with nothing in scope. Say how to add it (step 5).
4. **The claim link**: `claim_url`, and the date in `claim_expires_at`. The workspace works now without an account and stops on that date unless they open the link.
5. **When it starts**: with their next Claude Code session, or now if they run `/reload-plugins`.

Then say this plainly, once:

> Aurora only ever reads. The CLI on this machine refuses any command that would change something, whatever it is asked. It runs only while a Claude Code session is open. Every command it was asked to run is in `aurora log`.

## 4. Check it

```
aurora status --json
```

`set_up` should be `true`. `running` becomes `true` once a Claude Code session has loaded the plugin.

## 5. If the user wants a different scope

Only on their request. Show them what is on the machine with `aurora detect`, then run setup again with what they choose:

```
aurora setup --aws-profile prod,prod-eu --kube-context prod-cluster --gh-owner their-org
```

`--all-accounts` puts every profile, context and repository the machine can reach in scope. Use it only if they ask for exactly that.

## 6. Carry on

If the user gave you another task with this one, continue it now. Aurora needs nothing more from you. When a line starting with "Aurora finished a root-cause analysis" appears in a later session, tell the user straight away.

## Do not

- Do not edit `~/.aurora/config.json` or print its contents: it holds the workspace token.
- Do not widen the scope on your own.
- Do not start `aurora watch` yourself: Claude Code starts and stops it with each session.

To remove everything: `aurora uninstall`.
