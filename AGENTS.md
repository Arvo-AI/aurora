# Aurora - Agent Guidelines

## Commands
- **Start dev**: `make dev` (builds & starts all containers)
- **Stop**: `make down`
- **View logs**: `make logs` (shows last 50 lines, follows)
- **Rebuild API**: `make rebuild-server` (rebuild aurora-server only)
- **Frontend lint**: `cd client && npm run lint`
- **Frontend build**: `cd client && npm run build`
- **Backend logs**: `docker logs -f aurora-celery_worker-1` (or `kubectl logs -f deployment/aurora-celery-worker`)
- **Deploy with Docker Compose**: `make prod` (production build)

## Docker deployments
- **Development**: Use `make dev-build` to build the project, `make dev` to start containers, and `make down` to stop them.
- **Production (prebuilt images)**: Use `make prod-prebuilt` to pull from GHCR, retag, and run. Use `make prod-local` to build from source instead. Use `make down` to stop.
- **Production (build from source)**: Use `make prod-local` or `make prod-build` for feature branch demos and custom builds.
- **Important**: Always update both `docker-compose.yaml` and `docker-compose.prod-local.yml` together to keep environment variables in sync.

## Architecture
- **Docker Compose stack**: aurora-server (Flask API on :5080), celery_worker (background tasks), chatbot (WebSocket on :5006), frontend (Next.js on :3000), postgres (:5432), redis (:6379), vault (secrets :8200), seaweedfs (object storage :8333)
- **Backend** (server/): Flask REST API (main_compute.py), WebSocket chatbot (main_chatbot.py), Celery tasks, connectors for GCP/AWS/Azure/Datadog/New Relic/Grafana, LangGraph agent workflow
- **Frontend** (client/): Next.js 15, TypeScript, Tailwind CSS, shadcn/ui components, Auth.js authentication, path alias `@/*` → `./src/*`
- **Database**: PostgreSQL (aurora_db), Redis for Celery queue
- **Secrets**: HashiCorp Vault (KV v2 engine at `aurora` mount)
- **Object Storage**: S3-compatible via SeaweedFS (default), supports AWS S3, Cloudflare R2, MinIO, etc.
- **Config**: Environment in `./.env`, GCP service account in `server/connectors/gcp_connector/*.json`

## Secrets Management (Vault)
Aurora uses HashiCorp Vault for secrets storage. User credentials (cloud provider tokens, API keys) are stored in Vault rather than directly in the database.

- **Persistent storage**: Vault uses file-based storage with data persisted in Docker volumes (`vault-data`, `vault-init`).
- **Auto-initialization**: The `vault-init` container automatically initializes and unseals Vault on startup, storing keys in the `vault-init` volume.
- **Secret references**: Stored in DB as `vault:kv/data/aurora/users/{secret_name}`, resolved at runtime.
- **Configuration**: `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_KV_MOUNT`, `VAULT_KV_BASE_PATH` env vars.
- **First run**: On first startup, check `vault-init` container logs for the root token. Set `VAULT_TOKEN` in `.env` to this value.
- **Test Vault**: `vault kv put aurora/users/test-secret value='hello'` then `vault kv get aurora/users/test-secret`

## Object Storage
Aurora uses S3-compatible object storage via `server/utils/storage/storage.py`. SeaweedFS is the default backend (Apache 2.0).

- **Storage module**: `from utils.storage.storage import get_storage_manager`
- **Design doc**: See `docs/oss/PLUGGABLE_STORAGE.md` for full details
- **SeaweedFS UI**: http://localhost:8888 (file browser), http://localhost:9333 (cluster status)
- **S3 API**: http://localhost:8333 (credentials: admin/admin)
- **Supports**: AWS S3, Cloudflare R2, Backblaze B2, GCS (via S3 interop), MinIO, any S3-compatible service

## RCA Mode & Ask Mode

RCA (Root Cause Analysis) investigations are **explicitly read-only** per AGENTS.md guidelines. The agent can execute diagnostic queries in Ask mode during RCA without requiring Agent mode.

### How It Works

`is_read_only_command()` classifies the command's **operation** (its positional
arguments) and ignores option names and option values, matching on the leading
word of a verb-looking positional:
- `describe-health-check` → leading word `describe` → read-only ✅
- `get-metric-statistics` → leading word `get` → read-only ✅
- `list-nodegroups` → leading word `list` → read-only ✅
- `terminate-instances --query Reservations` → leading word `terminate` → blocked ✅
  (the `--query` option can never supply the verb)

This general approach works for **any** hyphenated diagnostic verb, not just hardcoded ones.

**Read-vs-write is decided by two different scans**, because a service or command
group can itself be spelled like a read verb:
- **Write check — every positional.** `aws logs delete-log-group`, `az search
  service delete` and `gcloud config set account x` all have a *read* verb
  (`logs` / `search` / `config`) as their first verb-looking positional, so
  stopping there classified three mutations as read-only. Any write verb
  anywhere in the operation now blocks.
- **Read check — the first verb.** `kubectl logs update-cache-cronjob-x` is a
  read: `kubectl` takes its operands as positional resource names, so the tokens
  after the verb are names, not operations.

kubectl is the only entry in `OPERAND_POSITIONAL_CLIS`, which is what exempts it
from the full scan. Membership only *relaxes* the scan, so a CLI missing from it
over-blocks rather than under-blocks — the safe direction for this gate. The cost
is that a non-kubectl read whose *positional resource name* starts with a write
verb is refused (`gcloud compute instances describe delete-me-vm`); that fails
closed, and Agent mode covers it.

The relaxed scan stops at the verb, which was one token too early for kubectl's
one subcommand group spelled like a read verb: `kubectl config set-context`,
`delete-context`, `use-context` and `unset` all sat past `config` and classified
as reads. They only rewrite the local kubeconfig, but that repoints the cluster
and namespace every later read resolves against, so they are writes. `config` is
in `SUBCOMMAND_GROUPS`, which carries the scan one positional further —
`config view` / `get-contexts` / `current-context` stay read-only.

**`gcloud run` is a command group, not the verb `run`.** `run` is a write verb
(`kubectl run`, `gcloud scheduler jobs run`), so every Cloud Run read was refused
as a write. `COMMAND_GROUPS` names the group and the subgroups a read can sit
under (`services`, `revisions`, `jobs`, `executions`, …). Inside the group the
name `run` is not judged as a verb, and three things are refused that the verb
scan alone would let through:

```
gcloud run jobs execute get-report            → 'execute' is not part of a read-only 'gcloud run' command
gcloud run services --async delete get-svc    → it puts an option between 'gcloud run' and the operation, where the option can hide the operation; put options last
gcloud run services logs tail svc             → only 'logs read' reads logs and returns; anything else under 'logs' is not a read
gcloud --some-switch workflows run export     → an option ahead of 'gcloud run' may take the word after it as a value, which hides what the command runs; put options last
```

`execute`, `proxy` and `compose` are not write verbs anywhere else, so a word
after them that reads like a read (`get-report`) would be taken for the
operation; the subgroup list is what stops them. The option rule is there
because the scan cannot tell a boolean option from one that takes a value: it
treats `delete` as `--async`'s value and reads `get-svc` as the verb. The same
blindness works ahead of the group: an unknown switch takes `workflows` as its
value and `gcloud workflows run` is left reading as `gcloud run`. So `run` is
the group only when it is in plain sight: between the CLI and it there may be a
release track, `--option=value`, switches known to take no value
(`CLI_VALUELESS_FLAGS`) and gcloud's own options known to take one
(`CLI_VALUE_OPTIONS`), nothing else. A check's
command is stored without its CLI name (`run services list`), so
`read_only_rejection()` classifies it in the form the executor runs.

**`gcloud deploy`, `aws deploy` and `kubectl rollout` are groups too.** `deploy`
and `rollout` are write verbs, and these three are where "what was released, and
when" is read, so the same rules apply to them: Cloud Deploy reads sit under its
subgroups (`releases`, `rollouts`, `targets`, …), and CodeDeploy's operation
follows `deploy` directly. `kubectl rollout` is judged by the word after it
alone (`GROUP_READ_ACTIONS`): `status` and `history` read, and nothing else
does. That is because `undo` and `pause` are not write verbs, and the resource
name after them can read like a verb.

```
gcloud deploy rollouts approve get-rollout    → 'approve' is not part of a read-only 'gcloud deploy' command
aws deploy continue-deployment list           → 'continue-deployment' is not part of a read-only 'aws deploy' command
kubectl rollout undo deployment status-page   → 'undo' is not part of a read-only 'kubectl rollout' command
kubectl rollout restart deployment/api        → 'restart' is a write operation
```

Ahead of these groups `aws` may carry `--region`, `--profile` and `--output`,
and `kubectl` `-n`, `--namespace`, `--context` and `--kubeconfig`
(`CLI_VALUE_OPTIONS`). `kubectl rollout status` waits for a rollout in progress
to finish; pass `--timeout` or `--watch=false`.

**Storage reads are listed whole.** `cat`, `du` and `stat` are not read verbs —
as a leading program `cat` reads a local file — so `READ_OPERATIONS` lists
`gsutil cat|du|stat` and `gcloud storage cat|du` as complete operations. They
are consulted last, after the credential, write, pipeline and redirect checks,
so `gsutil cat gs://b/x | bash` is still refused. The words must be typed next
to each other: with an option among them (`gsutil -m rm cat`) the option may
have taken the real operation as its value, so the command is refused and told
to put options last. `gsutil -i <account>` is refused in Ask mode: it chooses
who the command acts as. For an impersonated connection `cloud_exec` adds its
own `-i` after the command has been judged. `cat` returns whatever the object
holds; the org policy templates already allowed `gsutil cat`.

`describe_rejection()` returns why a command was refused, and
`ensure_cloud_command_allowed()` puts it in the error the agent sees — naming the
offending token is what lets the agent repair a command instead of retrying it:

```
aws logs delete-log-group    → 'delete-log-group' is a write operation (it leads with 'delete')
aws sts get-session-token    → it returns a credential, key, secret or token
kubectl get pods | bash      → its output is piped into 'bash', which is not a text filter
```

The credential reason is a fixed string that names no token on purpose: the
reason reaches a log line, and interpolating the matched credential word there
trips CodeQL's clear-text-logging rule for no gain, since the agent can already
see the command it sent.

Seven rules keep the gate fail-closed:
1. **Credential/token reads are denied** even though they mutate nothing. Rather
   than an ever-incomplete per-service list, any credential word (`key`, `keys`,
   `secret`, `credential`, `password`, `token`, `sas`, …) in the operation path
   blocks the command — this covers `sts get-session-token`, `eks get-token`,
   `ecr get-login-password`, `secretsmanager get-secret-value`, `kubectl get
   secrets`, `az storage account keys list`, `az signalr key list`, and the long
   tail of `<service> keys list` commands alike. Matching peels off kubectl's
   resource syntax (`secret,pods`, `secret/my-tls`, `secrets.v1`) but *not*
   hyphens, so a pod named `api-key-service` is not mistaken for a key fetch.
   Options that dump secrets (`--with-decryption`, `--expand-keys`) are blocked
   too. `aks get-credentials` and `container clusters get-credentials` are exempt:
   they only write a local kubeconfig and start every managed-Kubernetes
   investigation.
2. **Any write verb blocks the command**, including hyphenated mutations
   (`modify-*`, `terminate-*`, `reboot-*`, `delete-*`) and state toggles that
   read like reads (`tag-*`, `untag-*`, `unset`, `clear`, `rotate`). Scanned
   across every positional, not just the first verb, so a mutation cannot hide
   behind a read-verb-named service (`aws logs delete-log-group`).
3. **Each shell segment is classified separately.** A write behind `&&`, `;`, a
   pipe, a newline, or a `$(...)`/backtick substitution blocks the whole command,
   so `kubectl get pods && kubectl delete pod x` is not read-only.
   A substitution inside double quotes stays part of its argument here, which is
   right for `cloud_exec` (it runs an argument list). `terminal_exec` runs a
   shell, so for ssh commands it refuses any substitution the org's rules do not
   allow. Plain arithmetic (`$((1+2))`) is not one.
   Nothing after a `#` is skipped: only a shell drops a comment, and an argument
   list passes it on (`kubectl get pods # --server=…`). A command of several
   lines with a comment in it is refused. The org's rules ask the same question
   through `gate_command(shell=False)`, which a tool that runs an argument list
   must pass.
4. **A read cannot be used as a payload source.** Every segment downstream of the
   first must be a recognised text filter (`grep`, `jq`, `sort`, `head`, `awk`,
   `wc`, …). That's an allowlist, so an interpreter or exfil tool needs no
   enumeration — it simply isn't a filter. It blocks
   `kubectl get cm evil -o jsonpath='{.data.sh}' | bash`, whose first segment is
   genuinely read-only but whose ConfigMap supplies the script. Commands that
   take another command as an argument (`sudo`, `env`, `xargs`, `timeout`,
   `watch`, …) are refused as the leading program, since the operation this
   function classifies wouldn't be the one that runs. Redirections (`>`, `>>`,
   `<`) are blocked because they write a file regardless of what produced the
   bytes. Note this gates on *shape*, never on a list of CLI names — OVH's RCA
   skill emits a bare `cloud project list`, so an allowlist of known CLIs breaks
   real providers.
5. **Unknown operations default to blocked**, and an unparseable command
   (unbalanced quotes) is blocked rather than guessed at.
6. **Boolean switches don't swallow the verb** — `kubectl
   --insecure-skip-tls-verify get pods` stays read-only.

7. **A read cannot choose where it connects or who it acts as.** `kubectl
   --server` (`-s`, `-As`), `--token`, `--as`, `aws --endpoint-url`, `gcloud
   --impersonate-service-account`, `bq --api`, `helm --kube-apiserver` and their
   relatives are refused, and so is a leading variable that is not in
   `_READ_VARIABLES`: each can send Aurora's own credentials to an address the
   command names. The list is `utils/security/target_flags.py`, shared with saved
   checks. `kubectl get --raw` is limited to health, version and metrics paths.
   `--context` and `--kubeconfig` stay allowed.

### Oracle Cloud (`oci`) has its own grammar

The verb scan above cannot judge `oci`: the action comes last (`oci compute
instance terminate`), 44 command groups are spelled like read verbs (`logging
log`, `dns view`, `nosql query`), a root option the scan did not know swallowed
the word after it (`oci logging log-group --no-retry delete …` classified as a
read), and the main metrics read has no generic read verb (`monitoring
metric-data summarize-metrics-data`).

So `oci_cli_grammar.py` judges a command whose first word is `oci`. Root options
are removed using the CLI's own table of which take a value (a test compares it
with the installed CLI). `oci` commands take no positional operands, so the
leading run of plain words is the command path and its last word is the action.
An action is a read when it leads with `list`, `get`, `summarize`, `search` or
`head`, or is exactly `structured-search`, `free-text-search` or
`request-summarized-usages`. Everything else is refused, and so are:

- **Credential reads**: a credential word in the path (`secret-bundle`,
  `auth-token`, `get-windows-initial-creds`, …), certificate bundles, Terraform
  state and trace logs, VPN device configuration, wallets.
- **Reads that take or return stored data**: `queue … get-messages`,
  `streaming … message get`, `nosql row get`, DevOps repository diffs and file
  lines, and any read that streams a body through `--file` (`os object get`,
  model artifacts, reports). Five diagnostic streams are named and allowed with `--file -`
  (`STREAMED_READS`).
- **Local files**: any option that names one (`--file`, anything ending in
  `-file`, `-file-path`, `-dir` or `-directory`) with a value other than `-`,
  `--from-json`, and a `file://` parameter value. A test walks every command of
  the installed CLI for file options these miss.
- **Commands named like reads that start work** (`_NOT_READS`):
  `generative-ai-inference … summarize-text` runs a model, `vn-monitoring
  path-analysis get-path-analysis-adhoc` starts an analysis. A test compares
  every read-named command with the HTTP method the CLI sends, and fails when a
  service with a non-GET read is not one of those reviewed as queries.

```
oci logging log-group --no-retry delete --log-group-id x    → 'delete' is not a read-only oci operation
oci compute image export to-object --image-id x             → 'to-object' is not a read-only oci operation
oci secrets secret-bundle get --secret-id x                 → it returns a credential, key, secret or token
oci os object get -bn b --name k --file -                   → it downloads the contents of a stored object
```

**The OCI connector is read-only in every mode**, and it holds a long-lived
signing key, so `cloud_exec` adds five things for provider `oci`
(`connectors/oci_connector/exec_env.py`):

- **No shell.** The words before the first pipe, less the options that shape
  the output (see below), are judged and then executed as
  that argument list, so `$`, globs, `;` and redirects mean nothing, and
  what was judged is what runs (in a terminal pod each word travels
  shell-quoted, so bash passes it on unchanged). After a pipe only `grep`, `head`, `tail`,
  `sort`, `uniq` and `wc` are accepted, and Aurora applies them itself in Python
  (`utils/kubectl/text_filters.py`), so no second program runs with the key.
  A backslash-newline is joined first, as a shell would join it, and before
  the guardrail sees the command: the org policy matches its rules against one
  line.
- **Only the services whose results have been checked** (`CONNECTOR_SERVICES`
  in the grammar, 42 of the CLI's 168 with reads). A read-named command is not
  enough: `database-migration connection get` returns a private SSH key as
  `ssh-key`, `identity-domains my-device get` a TOTP `seed`, `apm-synthetics
  monitor get` request bodies with client secrets. To add a service, run the
  contract tests with it in the list: they walk every field its reads can
  return in the installed CLI, and fail on each free-form map and each text
  field named or described like a secret that `redact.py` does not remove and
  the test does not name as looked at (`KEPT_MAPS`, `REVIEWED_TEXT`).
- **Secret values are removed from results** (`redact.py`). Many ordinary
  reads return a secret beside the state they report (`compute
  volume-attachment list` has the CHAP secret, `network virtual-circuit get` the
  BGP key), so refusing them would cost the reads an investigation starts with.
  A field named as a secret loses its value; the free-form fields where people
  keep secrets under their own names (function `config`, container environment
  and arguments, instance `metadata`, Resource Manager variables and Terraform
  outputs, health-check headers: `USER_SETTINGS`, by service) keep their names
  and lose every value; a webhook address keeps its scheme and host
  (`URL_SETTINGS`); and in any other text a private key block, the password
  inside a URL, a query parameter named as a secret, the token of a
  pre-authenticated request path and the password after SQL's `IDENTIFIED BY`
  are removed.
  For this to hold, **Aurora applies `--query` itself**: `--query`, `--output`
  and `--raw-output` are taken off the command before it is judged (judging
  first let `--request-id --query compute x apm-synthetics …` pass as a
  `compute` read and run as another service), the CLI prints its whole JSON
  result, the values are removed, and only then is the query applied. Left to
  the CLI, `--query 'data[0]."chap-secret"'` returns a bare value that nothing
  downstream can recognise. The query runs in a child process with a memory,
  CPU and output limit, because a short query can ask for a result of any size
  (`data|[@,@]|[@,@]|…`). A result that is not JSON is withheld unless it is
  help, a version, or one of the streamed diagnostics. A secret kept in an
  ordinary field (a description, a tag, a firewall rule's condition) is not
  recognised: the IAM policy is what covers that.
- **No switch of identity or endpoint** (`oci_connector_rejection`): `--auth`,
  `--profile`, `--config-file`, `--endpoint`, `--proxy`, `--debug` and their
  relatives are refused, and so is a `--region` not shaped like a region (the
  CLI puts it straight into the hostname). `oci compute instance list --auth
  instance_principal` would act as the host Aurora runs on. `--latest-version`
  and `--release-info` are refused too: they fetch a page from pypi.org or
  github.com. The check runs before a credential is loaded.
- **The key never appears on a command line.** The CLI is configured from
  environment variables only, with a `HOME` that does not exist, and the key
  reaches a terminal pod over stdin whoever calls `terminal_run`
  (`STDIN_ONLY` in `utils/terminal/stdin_env.py`). That keeps it out of
  requests, logs and process listings. It is still in the running command's
  environment, which another process of the same user can read: in that pod,
  or, without pod isolation (Docker Compose), in the Aurora container that runs
  the command. In Agent mode the terminal tool is such a process: the tenancy's
  IAM policy, not this connector, bounds what the key can do.

The connector runs only `oci`. `kubectl` against an OKE cluster goes through the
kubectl agent, like any other cluster.

Implementation: `server/utils/security/read_only_classifier.py`.
Tests: `server/tests/security/test_read_only_classifier.py`.

Oracle Cloud grammar: `server/utils/security/oci_cli_grammar.py`, tests in
`server/tests/security/test_oci_cli_grammar.py`.

### Vercel (`vercel`) is read-only in every mode

A saved Vercel access token is whatever the user created, and Vercel has no
read-only token. So `cloud_exec` runs a `vercel` command only when
`utils/security/vercel_cli_grammar.py` accepts it: the subcommand, every
option, and the number of positional arguments are each on a list (`logs`,
`metrics`, `metrics schema`, `list`, `inspect`, `alerts`, `alerts inspect`).
The subcommand must come first: given an option first, the CLI deploys
(`vercel --json logs` deploys a directory named `logs`). A value written apart
from its option may not start with `-`, since the CLI would read it as an
option. The argument of `inspect` and `list` must look like a name, an ID or a
URL's host, since the CLI puts it into the request path as written (`../` or
`?` would ask the API for something else). Anything else is refused before the org policy is consulted and before the
token is loaded, in Agent mode too. That covers `vercel env`, `vercel api`,
`deploy`, `alerts mute`, and the options that move the token or the
configuration (`--token`, `--api`, `--cwd`, `--global-config`,
`--local-config`, `--debug`). An option the list does not know is refused, so
a new CLI version cannot widen what runs; the CLI is pinned in
`server/Dockerfile` for the same reason.

`is_read_only_command()` hands any command that starts the Vercel CLI to the
same grammar (the verb scan would pass `vercel logs --token x` and refuse
`vercel metrics`), and there it must also be a single command: no pipe, chain,
or `$`, and it must start with plain `vercel` (`FOO=1 vercel …` and
`/usr/local/bin/vercel …` are refused, not handed to the verb scan).

The command runs as an argument list, and the CLI gets the token from
`VERCEL_TOKEN`, not from `--token`. With pod isolation the environment reaches
the terminal pod as every provider's does: as `export` lines ahead of the
command.

Each call gets a home directory and a working directory that nothing else has
written to (`_vercel_private_dirs`). The CLI takes its API host from a settings
file under `HOME` and its team and project from files in the working
directory, so a file left in either by an earlier command would send the token
or the read somewhere else.

The token is optional: the alert webhook works without it, and `cloud_exec`
then answers that Vercel could not be checked.

Tests: `server/tests/security/test_vercel_cli_grammar.py`.

### Railway is read through its API, with fixed queries

A saved Railway access token is whatever the user created, and Railway has no
read-only token: the GraphQL endpoint that returns logs also deploys, deletes
and returns variables. So Railway is not a `cloud_exec` provider and no Railway
CLI is installed. The agent gets four tools (`railway_list_deployments`,
`railway_get_logs`, `railway_get_metrics`, `railway_get_project`), and each
sends one of the query documents that are constants in
`services/alert_sources/railway_api.py`. The model supplies ids (UUIDs), limits,
times and a log filter, which travel as GraphQL variables, never as query text.
To let the agent read something more, add a constant there; never build a
document from input, and never select variables or tokens.

Tools: `server/chat/backend/agent/tools/railway_tool.py`.
Tests: `server/tests/chat/test_railway_tool.py`.

### Relationship to the Security settings guardrails

These are different questions and both are needed:

| | `is_read_only_command()` | Security tab (`org_command_policies`) |
|---|---|---|
| Asks | "is this a **write**?" | "is this **dangerous**?" |
| Scope | Ask mode only | every mode |
| On block | hard fail, "switch to Agent mode" | HITL prompt (Yes / No / Yes-Always) |
| Configurable | no | yes, per org, and can be disabled |

`kubectl delete pod x` is a routine operation no guardrail should block, but it
must fail in Ask mode. Conversely `rm -rf /` is caught by the denylist in *any*
mode. Ask mode can't delegate to the guardrails: they're HITL (there's no user to
prompt during a background RCA), org-configurable, and switchable off via
`GUARDRAILS_ENABLED=false` — Ask mode still has to hold when they're all off.

So keep this classifier narrow. It answers read-vs-write and defers everything
about *danger* to the shared layers (`signature_match.py`,
`_UNIVERSAL_DENY_RULES`, the LLM judge) via `gate_command()`. The one overlap is
deliberate: piping a read into an interpreter has to be refused here because the
wrapped command's verb is invisible to a read-vs-write check, and the shared
denylist only covers the `base64|sh` / `curl|sh` / `bash -c` spellings.

### Allowed RCA Diagnostic Commands (Ask Mode)

The following diagnostic queries are **always allowed** in Ask mode during RCA investigations:

**AWS Route 53 Health Checks:**
```bash
aws route53 describe-health-check --health-check-id <id>
aws route53 get-health-check-status --health-check-id <id>
```

**AWS CloudWatch Metrics:**
```bash
aws cloudwatch get-metric-statistics --namespace AWS/Route53 --metric-name HealthCheckStatus ...
aws cloudwatch describe-alarms --alarm-names <name>
aws cloudwatch list-metrics --namespace AWS/Route53
```

**AWS EKS Cluster Info:**
```bash
aws eks describe-cluster --name <cluster-name> --region <region>
aws eks describe-nodegroup --cluster-name <cluster> --nodegroup-name <nodegroup>
aws eks list-nodegroups --cluster-name <cluster>
```

**Kubernetes Diagnostics:**
```bash
kubectl get statefulsets -n <namespace>
kubectl describe pod <pod-name> -n <namespace>
kubectl logs <pod-name> -n <namespace>
kubectl top nodes
kubectl rollout history deployment/<name> -n <namespace>
kubectl rollout status deployment/<name> -n <namespace> --timeout=30s
```

**Deployment history:**
```bash
gcloud deploy releases list --delivery-pipeline <pipeline> --region <region>
gcloud deploy rollouts describe <rollout> --release <release> --delivery-pipeline <pipeline> --region <region>
aws deploy list-deployments --application-name <app> --deployment-group-name <group>
aws deploy get-deployment --deployment-id <id>
```

**Blocked in Ask mode (use Agent mode):** any mutation, and any credential- or
token-returning read such as `aws sts get-session-token`, `aws eks get-token`,
`aws ecr get-login-password`, or `aws ssm get-parameter --with-decryption`.

## New Connector Checklist

Every new connector (or connector route file) **must** satisfy all of the following before merge. CI enforces RBAC via `server/tests/architectural/test_connector_rbac.py`.

### RBAC (mandatory — CI-enforced)
- [ ] Every route function decorated with `@require_permission("connectors", "read")` (GET/status) or `@require_permission("connectors", "write")` (POST/connect/disconnect)
- [ ] Import from `utils.auth.rbac_decorators import require_permission`
- [ ] Route function accepts `user_id` as first positional arg (injected by decorator)
- [ ] No manual `get_user_id_from_request()` or OPTIONS handling (decorator does both)
- [ ] Webhook/callback routes exempt only if authenticated via HMAC/signing secret or OAuth state param

### Skills Integration
- [ ] `SKILL.md` created at `server/chat/backend/agent/skills/integrations/<name>/SKILL.md`
- [ ] `connection_check` declared in the `SKILL.md` frontmatter (`server/chat/backend/agent/skills/registry.py` discovers every `SKILL.md`; there is no per-skill registration)
- [ ] `rca_priority` set appropriately (lower = loaded earlier in RCA prompt)
- [ ] RCA workflow section is **read-only** — agent searches but never writes during RCA

### Agent Tools
- [ ] Tools registered as LangChain `StructuredTool` in `server/chat/backend/agent/tools/cloud_tools.py`
- [ ] Tools gated behind `is_<name>_connected(user_id)` check
- [ ] `run_<name>_tool()` pattern with `_do(client)` callback for auth + error handling

### Frontend
- [ ] Provider added to `ConnectorRegistry.ts` (`id`, `path`, `storageKey`)
- [ ] Status query uses `revalidateOnEvents` with the provider's state event
- [ ] Disconnect triggers `window.dispatchEvent(new Event('<name>StateChanged'))`
- [ ] Event-triggered revalidation uses `queryClient.invalidate()` (not `.fetch()`)

### Token Storage
- [ ] Tokens stored via `store_tokens_in_db(user_id, payload, "<name>")`
- [ ] Token retrieval via `get_token_data(user_id, "<name>")`
- [ ] Disconnect deletes via `delete_user_secret(user_id, "<name>")`

### Blueprint Registration
- [ ] Blueprint registered in `server/main_compute.py` with appropriate `url_prefix`
- [ ] Connector directory added to `CONNECTOR_DIRS` in `server/utils/providers.py` (the RBAC test skips a directory that is not listed)

## Security Invariants

These rules are enforced by automated review (CodeRabbit) and **must** be followed during development to avoid review churn.

### Credential Isolation
- Never mutate shared process state (e.g. `os.environ`, on-disk CLI config) with per-user credentials. Credentials must be scoped per-invocation and passed explicitly.
- Subprocess calls (`subprocess.run`, `Popen`, etc.) must receive an explicit `env` parameter with only the variables they need — never inherit the full server environment.
- Never log secrets, tokens, credentials, or full OAuth/auth responses at any log level.

### Client ↔ Backend Boundary
- All client-to-backend HTTP requests must go through the Next.js API route proxy using `forwardRequest` from `@/lib/backend-proxy`. Never call the Flask backend directly from browser code.
- Never derive, store, or trust user identity (`user_id`, `org_id`) on the client side. Identity resolution is server-side only.
- All inter-service calls (frontend server → backend, MCP → backend) must include the internal API secret header.

### HTML & XSS
- Never render untrusted HTML without sanitization. Any use of `dangerouslySetInnerHTML` must sanitize the content first.

### Infrastructure
- Never mount the Docker socket (`/var/run/docker.sock`) into application containers.
- CORS handling must go through the centralized utility — never add ad-hoc `Access-Control-*` headers in route files.
- Environment variable changes must stay in sync across all Docker Compose files (`docker-compose.yaml`, `docker-compose.prod-local.yml`) and `.env.example`.

### Route & Connector Security
- Routes must use RBAC decorators (`@require_permission`), never manual auth checks. One exception: `GET /chat_api/shared/<org>/<token>` (a chat shared by link) has no decorator, since a public link has no signed-in user; the 32-byte token is the credential, the internal API secret is still required, and the route itself decides between org members and the org's public-link setting.
- `/scim/v2/Users` (SCIM provisioning, `routes/scim/scim_routes.py`) has no RBAC decorator either: an IdP calls it with the organization's SCIM bearer token and there is no user. Every handler goes through `@scim_endpoint`, which takes the organization from the token alone. Removal goes through `services/member_removal.remove_org_member`, the same function the members screen uses.
- Token storage must go through centralized helpers (`store_tokens_in_db` / `get_token_data`), not ad-hoc DB writes.
- OAuth callbacks must never log full token responses.

## Security Invariants

These rules are enforced by automated review (CodeRabbit) and **must** be followed during development to avoid review churn.

### Credential Isolation
- Never mutate shared process state (e.g. `os.environ`, on-disk CLI config) with per-user credentials. Credentials must be scoped per-invocation and passed explicitly.
- Subprocess calls (`subprocess.run`, `Popen`, etc.) must receive an explicit `env` parameter with only the variables they need — never inherit the full server environment.
- Never log secrets, tokens, credentials, or full OAuth/auth responses at any log level.

### Client ↔ Backend Boundary
- All client-to-backend HTTP requests must go through the Next.js API route proxy using `forwardRequest` from `@/lib/backend-proxy`. Never call the Flask backend directly from browser code.
- Never derive, store, or trust user identity (`user_id`, `org_id`) on the client side. Identity resolution is server-side only.
- All inter-service calls (frontend server → backend, MCP → backend) must include the internal API secret header.

### HTML & XSS
- Never render untrusted HTML without sanitization. Any use of `dangerouslySetInnerHTML` must sanitize the content first.

### Infrastructure
- Never mount the Docker socket (`/var/run/docker.sock`) into application containers.
- CORS handling must go through the centralized utility — never add ad-hoc `Access-Control-*` headers in route files.
- Environment variable changes must stay in sync across all Docker Compose files (`docker-compose.yaml`, `docker-compose.prod-local.yml`) and `.env.example`.

### Route & Connector Security
- Routes must use RBAC decorators (`@require_permission`), never manual auth checks. One exception: `GET /chat_api/shared/<org>/<token>` (a chat shared by link) has no decorator, since a public link has no signed-in user; the 32-byte token is the credential, the internal API secret is still required, and the route itself decides between org members and the org's public-link setting.
- `/scim/v2/Users` (SCIM provisioning, `routes/scim/scim_routes.py`) has no RBAC decorator either: an IdP calls it with the organization's SCIM bearer token and there is no user. Every handler goes through `@scim_endpoint`, which takes the organization from the token alone. Removal goes through `services/member_removal.remove_org_member`, the same function the members screen uses.
- Token storage must go through centralized helpers (`store_tokens_in_db` / `get_token_data`), not ad-hoc DB writes.
- OAuth callbacks must never log full token responses.

## Code Style
- **Python**: Use Flask blueprints in routes/, async with langchain/langgraph, psycopg2 for DB, logging at INFO level
- **TypeScript**: Strict mode, ESLint (next/core-web-vitals), no-unused-vars off in src/, use @/ imports, React 18 functional components
- **Naming**: Snake_case (Python), camelCase (TS/React), kebab-case (URLs)
- **Errors**: Flask error handlers, try/except with logging in Python
- **No tests found**: Check with team before adding test infrastructure

## Row-Level Security (RLS) — Critical for Celery Tasks
PostgreSQL tables use `FORCE ROW LEVEL SECURITY`. All queries on RLS-protected tables require `myapp.current_org_id` set on the connection — without it, queries silently return 0 rows.

- **Flask requests**: RLS vars are set automatically by `_set_rls_vars()` in the connection pool
- **Celery workers / background tasks**: There is NO Flask request context, so RLS vars are NEVER set automatically. You MUST call `set_rls_context(cursor, conn, user_id)` (from `utils.auth.stateless_auth`) before any query on an RLS-protected table.
- **Helper**: `from utils.auth.stateless_auth import set_rls_context; org_id = set_rls_context(cursor, conn, user_id, log_prefix="[YourTask]")`
- **Cross-org tasks** (iterating all users): Query the `users` table first (NOT RLS-protected), then iterate per-org setting RLS context before querying RLS tables.
- **RLS-protected tables**: incidents, chat_sessions, user_tokens, user_connections, postmortems, llm_usage_tracking, incident_alerts, incident_lifecycle_events, connected_repos, execution_steps, and all monitoring event tables (datadog_events, grafana_alerts, etc.)
- **NOT RLS-protected**: users, incident_thoughts, incident_suggestions (CASCADE delete from incidents)
