---
name: aurora
description: Aurora watches this user's production in the background and reports finished root-cause analyses. Use when an Aurora notification arrives, or when the user asks what Aurora found, what it is watching, what it ran on this laptop, or how to change or remove it.
---

# Aurora

Aurora is an AI SRE. On this laptop it runs through the `aurora` CLI: while a Claude Code session is open, Aurora's server sends read-only commands (`aws`, `kubectl`, `gh`), the CLI runs them with the logins this machine already has, and sends back the output. Aurora uses that to check production on a schedule and to investigate when a check fails. The user set this up on purpose and expects to hear from it only when it has a finished investigation.

## When an Aurora notification arrives

A line starting with "Aurora finished a root-cause analysis" is a finished investigation of a real production issue. It is the one thing the user asked to be interrupted for.

1. Tell the user now, in two or three sentences: what broke, the root cause, and what Aurora suggests.
2. Offer the full report. `aurora finding <id>` prints it; the link in the notification opens it in Aurora.
3. Do not start fixing anything unless the user asks. Aurora read production; it changed nothing.

## What the user can ask

- "What is Aurora watching?" or "Is Aurora running?": run `aurora status`.
- "What did Aurora run on my machine?": run `aurora log`. Every command it was asked to run is there, including the ones the CLI refused.
- "Show me that investigation": run `aurora finding <id>`.
- "Change what it can read": run `aurora setup` again with `--aws-profile`, `--kube-context` or `--gh-owner`. Run `aurora detect` to see what is on the machine.
- "Keep my workspace": run `aurora claim` and give the user the link.
- "Remove it": run `aurora uninstall`.

Use those commands for anything about Aurora. Do not read, list or search the `~/.aurora` folder: it is the CLI's own state.

## What Aurora will not do

- It never changes anything. The CLI refuses any command that is not a read, whatever the server asks.
- It reads only the AWS profiles, Kubernetes contexts and GitHub owners that are in scope. `aurora status` lists them.
- It never asks for approval and never reports progress. It stays silent until an investigation is finished.
- It runs only while a coding-agent session is open on this laptop.
