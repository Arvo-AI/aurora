---
name: gitlab
id: gitlab
description: "GitLab code repository integration for reading and searching source code, investigating code changes, deployments, commits, MRs, and suggesting fixes during RCA"
category: code_repository
connection_check:
  method: get_credentials_from_db
  provider_key: gitlab
  required_field: base_url
tools:
  - gitlab
index: "Code repo — discover projects, read and search source code, check pipelines/commits/MRs, suggest & apply fixes (GitLab)"
rca_priority: 3
allowed-tools: gitlab
metadata:
  author: aurora
  version: "2.0"
---

# GitLab Integration

## Overview
GitLab integration for investigating code changes during Root Cause Analysis and managing code fixes.
Connected via org-level Group Access Token. Instance: {base_url}

## Instructions

### Single Tool — Multiple Actions
All GitLab operations use the `gitlab` tool with an `action` parameter:

| Action | Purpose | Required Params |
|--------|---------|-----------------|
| `list_projects` | Discover connected projects | — |
| `get_file_contents` | Read a file (verbatim, paged when large) | file_path |
| `find_in_file` | Lines of one file that match a pattern | file_path, query |
| `get_directory_tree` | Files and folders under a path | — (file_path = directory, recursive) |
| `search_code` | Search a project's code for a term | query |
| `deployment_check` | CI/CD pipelines | repo (or auto) |
| `commits` | Recent commits + correlation | repo (or auto) |
| `diff` | File changes for a commit | commit_sha |
| `merge_requests` | Merged MRs in time window | repo (or auto) |
| `suggest_fix` | Propose a code fix | file_path, suggested_content, fix_description, root_cause_summary |
| `apply_fix` | Create MR from suggestion | suggestion_id |
| `commit_terraform` | Push Terraform files | repo, commit_message |

### Reading Code
Read the code itself; a commit list or a diff summary is not the code.

- **Find where something lives:** `gitlab(action='search_code', repo='namespace/project', query='<error text, function, metric or config name>')`
  returns matching files with the line each snippet starts at. It searches the default branch unless `branch` or `commit_sha` is given.
- **See what a project contains:** `gitlab(action='get_directory_tree', repo='namespace/project', file_path='<dir>', recursive=true)`
  (omit `file_path` for the project root).
- **Read a file:** `gitlab(action='get_file_contents', repo='namespace/project', file_path='<path>')`
  Large files come back in verbatim pages. The page header says `[lines X-Y of N — pass start_line=<n> commit_sha=<sha> to continue]`
  (or `start_char=<offset>` for one oversized line) — follow it to read further; the `commit_sha` pin keeps every page on the same file version.
- **Jump inside a large file:** `gitlab(action='find_in_file', repo='namespace/project', file_path='<path>', query='<text or regex>')`
  returns `L<line>: <text>` matches; then `get_file_contents` with `start_line=<match line>`.
- Reads use the default branch unless you pass `branch` (branch or tag) or `commit_sha`. To see the code as it was when an incident
  started, pass the `commit_sha` of the last commit before it.

### RCA Investigation Workflow
Code changes are the most common root cause of incidents.
Investigate GitLab BEFORE deep-diving into infrastructure.

**Step 1 — Discover projects:**
`gitlab(action='list_projects')` — returns all connected projects.

**Step 2 — Check pipelines (did something just ship?):**
`gitlab(action='deployment_check', repo='namespace/project', incident_time='<ISO8601>')`
Finds failed pipelines and pipelines completed within 2 hours of the incident.

**Step 3 — Check commits (what code changed?):**
`gitlab(action='commits', repo='namespace/project', incident_time='<ISO8601>')`
Lists commits with automatic suspicious-commit flagging.

**Step 4 — Inspect suspicious changes:**
`gitlab(action='diff', repo='namespace/project', commit_sha='<sha>')`
Shows file-level additions/deletions. Prioritize config/infra files.
Diffs are truncated: read the changed file with `get_file_contents` before concluding what a change does.

**Step 5 — Check merged MRs:**
`gitlab(action='merge_requests', repo='namespace/project', incident_time='<ISO8601>')`
Finds MRs merged in the time window; recently merged MRs are flagged.

### Post-RCA Remediation (after user approval)

These actions are NOT part of the RCA investigation. Only use after presenting findings and receiving user approval.

**Suggest fix:**
First read the current file with `gitlab(action='get_file_contents', file_path=...)`. Then:
`gitlab(action='suggest_fix', file_path=..., suggested_content=..., fix_description=..., root_cause_summary=...)`
Suggests a fix stored for user review. User can approve, then use `action='apply_fix'`.

**Apply fix (requires user approval):**
`gitlab(action='apply_fix', suggestion_id=<id>)`
Creates a branch and Merge Request with the approved fix.

### Important Rules
- Pass `incident_time` on every RCA call for automatic time correlation.
- Use `time_window_hours` (default 24) to widen/narrow the search.
- If only one project connected, `repo` auto-resolves. If multiple, pass `repo=` explicitly.
- Projects are REMOTE — read them with the gitlab tool (`get_file_contents`, `find_in_file`, `get_directory_tree`, `search_code`), never local shell commands.
- No commits in the time window does not mean the code is irrelevant: when an alert names a threshold, error or job, find it with `search_code` and read it.
- Look for: config changes, k8s manifests, Terraform, dependency updates.
