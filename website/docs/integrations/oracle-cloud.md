---
sidebar_position: 7
---

# Oracle Cloud (OCI)

This page is for the people who decide whether Aurora gets access to an Oracle Cloud Infrastructure (OCI) tenancy, and for the people who set it up. It says what to create in the tenancy, what that access allows at Oracle, what Aurora does and does not do with it, and how to take it away again.

Aurora connects as an IAM user you create for it, with an API signing key you add to that user. Aurora's agent uses that identity to read the state of the tenancy while it investigates an incident. Oracle decides what the identity can read; Aurora additionally refuses any command that would change something.

## What you get

During an investigation, or when someone asks in chat, the agent can look at:

- **Kubernetes Engine (OKE)**: clusters, node pools and node state. Pods, events and logs come through the [Aurora kubectl agent](./connectors.md#installing-the-kubectl-agent), installed in the cluster.
- **Compute**: instances and their state.
- **Autonomous Database**: state, configuration, metrics and backups. Not SQL sessions or data.
- **Load balancers**, and **networking** (VCNs, subnets, route tables, security lists, network security groups and their rules, gateways).
- **Object, block and file storage**: metadata and usage, not contents.
- **Monitoring** metrics and alarms, **Logging** search, and **Audit** events.
- **Integration pipelines and failover**: Oracle Integration instances, GoldenGate deployments and connections, Service Connector Hub connectors, and Full Stack Disaster Recovery protection groups, plans and plan runs.

It can do this in any region your tenancy is subscribed to.

Aurora reads a fixed list of Oracle Cloud services, the ones an incident investigation uses. In the `oci` CLI's names: `announce`, `api-gateway`, `audit`, `autoscaling`, `bastion`, `bv`, `ce`, `certificates`, `compute`, `compute-management`, `container-instances`, `database-management`, `db`, `disaster-recovery`, `dns`, `events`, `fn`, `fs`, `goldengate`, `health-checks`, `iam`, `integration`, `kms`, `lb`, `limits`, `logging`, `logging-search`, `monitoring`, `mysql`, `network`, `nlb`, `nosql`, `ons`, `opsi`, `os`, `psql`, `queue`, `redis`, `resource-manager`, `sch`, `search`, `streaming`, `usage-api`, `vn-monitoring`, `waf` and `work-requests`. A command for any other service is refused, whatever your IAM policy allows: see [Secrets inside results](#secrets-inside-results) for why.

## What Aurora will not do

- **Change anything.** Aurora refuses every Oracle Cloud (`oci`) command that creates, changes or deletes a resource, in every chat mode, whatever your IAM policy would allow. When a fix is needed, the agent writes out the command for a person to review and run.
- **Fetch credentials.** Aurora refuses `oci` commands whose purpose is to return a credential: Vault secret contents, auth tokens, API keys, Autonomous Database wallets, Windows initial passwords, and Terraform state from Resource Manager.
- **Show secrets that come back with other details.** Many ordinary reads return a secret beside the state they report: a volume attachment includes its CHAP secret, a FastConnect virtual circuit its BGP key, a function its configuration. Aurora removes these values before the agent sees the result, so they are not shown in the chat or saved in its history. See [Secrets inside results](#secrets-inside-results) for what is covered and what is not.
- **Read a service it has not checked.** Aurora can only remove secrets from results whose fields it knows, so it reads the services listed above and refuses the rest, for example Identity Domains, Database Migration and Data Integration, whose results carry credentials under names that do not say so.
- **Switch identity or endpoint.** Aurora refuses `oci` options that would use another profile, another key, a session token, a different endpoint, or a raw API request.
- **Run Terraform** against the tenancy.

These refusals are enforced by Aurora's software. They are one of three layers, described in [How access is limited](#how-access-is-limited). The layer you control directly is the IAM policy, and the policy below is written so that it does not rely on Aurora's refusals for anything it can enforce itself.

## Prerequisites

- An Aurora account with permission to manage connectors (connectors write).
- In Oracle Cloud, someone who can create a user and a group (the `Administrators` group, or the identity domain's identity domain administrator or user administrator role) and someone who can create a policy in the tenancy's root compartment (the `Administrators` group, or a group allowed to `manage policies in tenancy`).
- If you want pod-level access to OKE clusters: the [Aurora kubectl agent](./connectors.md#installing-the-kubectl-agent) installed in each cluster.
- Your tenancy must be in Oracle's commercial realm (`oc1`). Government and sovereign realms have not been tested.

## How access is limited

Three independent layers sit between Aurora and your tenancy. Each is configured and enforced separately, so a mistake in one is not a mistake in the others.

1. **The IAM policy at Oracle**, which you write and control. Oracle evaluates it on every API call and refuses anything no policy allows. If your tenancy has enabled deny policies, a `deny` statement overrides the `Allow` lines below.
2. **The connector's read-only enforcement** in Aurora. Every `oci` command the agent tries is classified before it runs; anything that is not a read, returns a credential, belongs to a service Aurora has not checked, or switches identity or endpoint is refused, and secret values are removed from the results of the reads that do run. This applies in every chat mode, whatever the IAM policy allows.
3. **Your organization's command policy** in Aurora (**Settings → Security**). If that policy already has allow rules and none of them is the **Oracle Cloud read-only operations** rule, the agent's `oci` commands are refused until the rule is there. When an Aurora admin connects Oracle Cloud, Aurora adds that one rule and says so. When someone who is not an admin connects, Aurora adds nothing and tells them an admin has to add the rule. An admin can disable or delete the rule in **Settings → Security** (a deleted rule comes back only when an admin connects Oracle Cloud again), and can add a deny rule for a particular service. A deny rule applies only while the denylist is switched on, and in a chat the person asking can still approve a command it catches; a background investigation has nobody to ask, so there the command is refused.

Layers 2 and 3 limit what Aurora runs. Only layer 1 limits what the key itself can do, wherever it is used, which is why the policy below grants nothing Aurora should not read.

---

## Set up in the Oracle console

The steps below use the names `aurora-readonly` (group), `aurora-investigator` (user) and `aurora-readonly-policy` (policy). Use your own naming convention if you have one.

:::note Two console layouts
Most tenancies now use **identity domains**: users and groups are managed inside a domain (usually `Default`), under **Identity & Security → Identity → Domains**. Older tenancies that have not been migrated manage users and groups directly under **Identity & Security → Identity → Users** and **Groups**. The steps below give both. Oracle changes console labels from time to time; if a label differs, Oracle's [Adding an API Signing Key](https://docs.oracle.com/en-us/iaas/Content/Identity/access/to_upload_an_API_signing_key.htm) and [Creating a User](https://docs.oracle.com/en-us/iaas/Content/Identity/users/create-user-accounts.htm) pages are the reference.
:::

### 1. Create a group

- **Identity domains:** **Identity & Security → Identity → Domains**, select the domain (usually `Default`) and open the **User management** tab. The page lists **Users** first and **Groups** below them: scroll down to **Groups** and select **Create group**. Name it `aurora-readonly`. (Not **Dynamic groups**, which hold compute instances, not users.)
- **Without identity domains:** **Identity & Security → Identity → Groups → Create Group**.

### 2. Create the user

- **Identity domains:** on the same **User management** tab, under **Users**, select **Create**. Enter a first and last name (for example `Aurora` / `Investigator`). To use a username that is not an email address, clear **Use the email address as the username** and enter `aurora-investigator`. An email address is still required in most domains, and always in the Free domain type a new tenancy starts with; a team mailbox works. Oracle sends it an activation email, which you can ignore: the user never signs in to the console. You can tick the `aurora-readonly` group on the same form.
- **Without identity domains:** **Identity & Security → Identity → Users → Create User**, then add it to the group from the group's page.

The user needs no console password and no other credentials. Do **not** add it to the `Administrators` group or to any other group: its access should come only from the policy in step 4.

:::warning Check before you start: can this tenancy hold a local user with an API key?
In tenancies with identity domains or federation (Okta, Microsoft Entra ID and so on), three settings can stop this step. Check them with whoever owns the identity domain:

- **Who may create users in the domain.** Some organizations provision every user from their identity provider and forbid local users. Aurora needs a user that exists in OCI and can hold an API key; it does not need to sign in to the console.
- **The user's API keys capability.** Each user has capabilities (API keys, auth tokens, SMTP credentials, customer secret keys, OAuth 2.0 client credentials and others) that an administrator can enable or disable. **API keys** must be enabled for `aurora-investigator`. Oracle enables these by default for new users, but your organization may have changed that. See [Editing a user's capabilities](https://docs.oracle.com/en-us/iaas/Content/Identity/users/edit-users-capabilities.htm).
- **Provisioning from your identity provider.** If the domain is synchronised from an external directory, confirm that a user created directly in OCI is not removed or overwritten by the next sync.
:::

### 3. Add the user to the group

If you did not tick the group when creating the user: open the `aurora-readonly` group, choose **Assign user to groups** (identity domains) or **Add User to Group** (older tenancies), and add `aurora-investigator`.

### 4. Write the policy

**Identity & Security → Identity → Policies**, make sure the compartment selector shows the **root compartment** (the tenancy), then **Create Policy**. Name it `aurora-readonly-policy`, switch to the manual editor, and paste one of the options below.

Statements that end in `in tenancy` must be in a policy attached to the root compartment.

:::note Group in a non-default identity domain
If the group is not in the `Default` identity domain, name the domain in each statement: `Allow group 'MyDomain'/'aurora-readonly' to …`. For the `Default` domain, the domain name can be left out. See Oracle's [policy syntax](https://docs.oracle.com/iaas/Content/Identity/policysyntax/subject.htm).
:::

#### Option A: narrow (recommended)

```text
Allow group aurora-readonly to inspect all-resources in tenancy
Allow group aurora-readonly to read instances in tenancy
Allow group aurora-readonly to read cluster-family in tenancy
Allow group aurora-readonly to read metrics in tenancy
Allow group aurora-readonly to read alarms in tenancy
Allow group aurora-readonly to read log-groups in tenancy
Allow group aurora-readonly to read log-content in tenancy
Allow group aurora-readonly to read load-balancers in tenancy
Allow group aurora-readonly to read nat-gateways in tenancy
Allow group aurora-readonly to read public-ips in tenancy
Allow group aurora-readonly to read network-security-groups in tenancy
Allow group aurora-readonly to use network-security-groups in tenancy where any {request.permission='NETWORK_SECURITY_GROUP_LIST_SECURITY_RULES', request.permission='NETWORK_SECURITY_GROUP_LIST_MEMBERS'}
Allow group aurora-readonly to read buckets in tenancy
Allow group aurora-readonly to read audit-events in tenancy
```

What each line grants, from Oracle's [policy reference](https://docs.oracle.com/en-us/iaas/Content/Identity/Reference/policyreference.htm) and the per-service pages linked below:

| Statement | What it allows | Why Aurora needs it |
|---|---|---|
| `inspect all-resources` | List most resource types, without confidential information or user-specified metadata. Also covers region subscriptions, the tenancy name and the compartment list (`inspect tenancies` / `inspect compartments`), Autonomous Database details and backups (`GetAutonomousDatabase` and `ListAutonomousDatabaseBackups` need only `inspect`), and block volume details (`GetVolume` needs only `inspect`) | Finding what exists, where, and in what state |
| `read instances` | `GetInstance`, `ListInstances` | Compute state, and the instances behind OKE node pools |
| `read cluster-family` | Cluster and node pool details (`GetCluster`, `GetNodePool`) and OKE work requests | OKE investigation |
| `read metrics` | `SummarizeMetricsData` (querying metric values) | Monitoring metrics, including Autonomous Database and load balancer metrics |
| `read alarms` | `GetAlarm`, `GetAlarmHistory` | What fired and when. Listing alarms and their status needs only `inspect` |
| `read log-groups` | `GetLogGroup`, `GetLog` | Finding the right log |
| `read log-content` | Log search | Reading log lines |
| `read load-balancers` | Load balancer, backend set, backend and health checker details, and the list of certificates on the load balancer | Load balancer investigation |
| `read nat-gateways`, `read public-ips`, `read network-security-groups` | NAT gateways, reserved public IPs and network security groups, which `inspect` does not list. VCNs, subnets, VNICs, route tables, security lists and the other gateways are already fully visible with `inspect` | Network path investigation |
| `use network-security-groups where …` | Only the two permissions named: listing a network security group's rules and its VNICs. At Oracle these sit under `use`, not `read`; the `where` clause leaves out the third `use` permission, which changes a group's members | Whether a rule is blocking traffic |
| `read buckets` | Bucket configuration: lifecycle, retention and replication policies, multipart uploads, and the list of pre-authenticated requests | Storage investigation. Object **contents** need `read objects`, which this policy does not grant |
| `read audit-events` | Audit log (`ListEvents`) | "Who changed what, when" |

For these services on Aurora's list, the lines above allow listing resources but not reading their details. Add the line for each one you use:

```
Allow group aurora-readonly to read functions-family in tenancy
Allow group aurora-readonly to read orm-family in tenancy
Allow group aurora-readonly to read compute-container-family in tenancy
Allow group aurora-readonly to read health-check-monitor in tenancy
Allow group aurora-readonly to read api-gateway-family in tenancy
Allow group aurora-readonly to read bastion-family in tenancy
Allow group aurora-readonly to read dbmgmt-family in tenancy
Allow group aurora-readonly to read opsi-family in tenancy
Allow group aurora-readonly to read integration-instance in tenancy
Allow group aurora-readonly to read goldengate-family in tenancy
Allow group aurora-readonly to read serviceconnectors in tenancy
Allow group aurora-readonly to read disaster-recovery-family in tenancy
```

The first four are Functions, Resource Manager, Container Instances and Health Checks. They return settings where teams often keep secrets: a function's configuration, Terraform variables and outputs, a container's environment variables, the headers a health check sends. Aurora removes those values before the agent sees them (see below), but the key itself can read them.

`read dbmgmt-family` and `read opsi-family` let the key read SQL statements, execution plans, alert logs and AWR reports from the databases those services manage. Leave them out if that text is more than you want an investigation to see.

The last four are Oracle Integration, GoldenGate, Service Connector Hub and Full Stack Disaster Recovery, for integration pipelines and failover between regions. A GoldenGate connection returns the endpoints and user names of the systems it replicates between, and its Kafka client properties; a disaster recovery plan returns the commands its steps run. Aurora removes the properties and the commands (see below). Oracle does not return GoldenGate's passwords and keys at all.

**What this policy deliberately leaves out:**

- `read objects`: downloading object contents (`GetObject`).
- `read secret-bundles` (or `read secret-family`): reading Vault secret contents (`GetSecretBundle`).
- `read virtual-network-family`: at Oracle, `read` on the networking family includes the **shared secrets of IPSec VPN tunnels** (`GetIPSecConnectionTunnelSharedSecret`) and the VPN device configuration. The four networking lines above grant what an investigation needs without it.
- `read autonomous-databases`: at Oracle, `read` on Autonomous Databases adds `AUTONOMOUS_DATABASE_CONTENT_READ`, which allows **downloading the database wallet** (`GenerateAutonomousDatabaseWallet`) and performance data. Aurora does not need it: the database's state and configuration are available with `inspect`, and its metrics come from `read metrics`.
- Anything with `use` or `manage`.

**What this policy still exposes, so you can judge it:**

- `inspect` on IAM policies returns the policy statements themselves, and `inspect` on networking returns the full contents of security lists and route tables. Oracle documents both as exceptions to "inspect hides details". `inspect all-resources` also lists users and groups by name, and lists object names in buckets (`ListObjects` needs only `inspect objects`).
- `read instances` returns user-provided instance metadata, which includes any cloud-init `user_data`. Aurora removes the values of instance metadata from what the agent sees (see below), but the key itself can still read them.
- Listing volume attachments returns the CHAP secret of an iSCSI attachment that uses CHAP. Aurora removes it from what the agent sees; the key itself can read it.
- `read log-content` returns whatever your services write to OCI Logging.
- `read audit-events` returns the audit trail of API calls in the tenancy, including who made them.

#### Secrets inside results

Aurora removes these values from the result of an `oci` command before the agent sees it:

- **Fields that Oracle names as secrets**, in any command: a field whose name contains `password`, `secret`, `token`, `passphrase` or `credential`, a key that is not a public key or an identifier (`bgp-md5-auth-key`, `api-key`, `private-key`), an `Authorization` header in an audit event, a pre-authenticated request URL. The field stays in the result with its value replaced by `[removed by Aurora]`. A field that only points at a secret, such as `secret-id`, is left as it is.
- **Free-form settings where teams keep secrets under their own names**: a function's or Functions application's `config`; a container's environment variables, command, arguments and mounted configuration files; a compute instance's and instance configuration's `metadata` (which holds `user_data`) and iPXE script; an OKE node pool's node metadata and a cluster add-on's configuration; Resource Manager stack and job variables, the values of a job's Terraform outputs, and the attributes of the resources a job manages; an OCI Cache user's ACL string; the data a network load balancer's TCP or UDP health check sends; the header and query values an API Gateway route adds to a request; the values bound into a Database Management SQL job; the command line of a process that Ops Insights reports on a host; an Object Storage bucket's user metadata; a GoldenGate Kafka connection's producer and consumer properties and the extra connection-string attributes of a GoldenGate database connection; the command line and the function request body of a disaster recovery plan step; the headers a health check sends; the header values a load balancer rule adds; a SAML identity provider's extra attributes. The names stay and every value is removed, so the agent can see that `DB_HOST` is set but not what it is set to.
- **Webhook addresses**: a notification subscription's endpoint, a Functions application's syslog URL and an Ops Insights AWR hub's mailbox URL keep their scheme and host (`https://hooks.slack.com/[removed by Aurora]`), because the rest of such an address is often a token. An email address is left as it is.
- **In any other text**: a private key block, the password inside a URL (`postgres://app:[removed by Aurora]@db`), the value of a URL query parameter whose name says it is a secret (`?api_key=[removed by Aurora]`, or a JDBC URL's `;password=[removed by Aurora]`), the token in the path of a pre-authenticated Object Storage request, and the password after `IDENTIFIED BY` in SQL.

This works only for results whose fields Aurora knows. For each service on the list above, every field its read commands can return was looked at. A test repeats that walk against the installed `oci` CLI and fails on a free-form map, or a text field whose name or description suggests a secret, that nobody has looked at. A new field with an ordinary name and description, such as `notes`, passes that test. That is why Aurora refuses services that are not on the list.

What this does not cover:

- **A secret kept in an ordinary field**, such as a description, a display name, a tag, or the condition of a firewall or routing rule that compares a header with a shared value. Aurora cannot tell it from any other text.
- **SQL text and database reports.** Database Management and Ops Insights show SQL statements, execution plans, alert log lines and AWR reports as the database recorded them. A value written into a statement is shown, except a password after `IDENTIFIED BY`.
- **Console history.** The serial console output of an instance is text, and is shown as the instance printed it.
- **Logs.** `read log-content` returns whatever your services write to OCI Logging. A log line that prints a password is shown as it was written, except for JSON fields with one of the names above.
- **The key.** This is what Aurora shows the agent, not what the key can read. Anyone holding the key could call Oracle directly, which is why the policy above grants as little as it does.

#### Option B: broad

```text
Allow group aurora-readonly to read all-resources in tenancy
```

This is shorter to write and review, but it grants much more at Oracle than Aurora needs. `all-resources` covers every OCI resource type, and `read` includes "the actual resource itself". In particular it grants:

- `read secret-bundles`, which is the contents of every Vault secret the group can reach;
- `read objects`, which is the contents of every object in Object Storage;
- `read autonomous-databases`, which includes Autonomous Database wallet download;
- `read virtual-network-family`, which includes the shared secrets of IPSec VPN tunnels.

With Option B, Aurora's own refusal of those commands is the only thing between the agent and that data. Oracle would allow the calls. We recommend Option A for this reason.

#### Limiting Aurora to one compartment

To give Aurora only part of the tenancy, replace `in tenancy` with `in compartment <name>` in every statement of either option. For a nested compartment use the path, for example `in compartment Production:Payments`; or use `in compartment id <compartment OCID>`. A statement for a compartment also applies to the compartments inside it ([policy inheritance](https://docs.oracle.com/en-us/iaas/Content/Identity/policieshow/Policy_Inheritance.htm)).

With a compartment-scoped policy:

- **Set the default compartment in Aurora** to that compartment's OCID when you connect (see [Connect in Aurora](#connect-in-aurora)). Otherwise Aurora starts from the root compartment, where the user can see nothing.
- **Optionally add two tenancy-level lines** so that Aurora can list the tenancy's subscribed regions and its compartment names:

  ```text
  Allow group aurora-readonly to inspect tenancies in tenancy
  Allow group aurora-readonly to inspect compartments in tenancy
  ```

  These reveal the tenancy name, its regions and the names of all compartments, nothing inside them. Without them, Aurora works only in the region you enter when connecting and the agent does not know your compartments by name.
- Audit events are read for the compartment only.

### 5. Add an API key to the user

Open the user (**Domains → your domain → Users → aurora-investigator**, or **Identity → Users → aurora-investigator** in older tenancies). Under **Resources**, select **API keys** (in the newer console: the **Tokens and keys** tab, section **API keys**), then **Add API key**. Either:

- **Generate API key pair**: select **Download private key** and keep the file safe, then **Add**. You only need the private key for Aurora.
- **Choose public key file** or **Paste a public key**: if your security team generates keys itself. The key must be RSA, at least 2048 bits, in PEM format (not the `ssh-rsa` format used for SSH). For example:

  ```bash
  openssl genrsa -out aurora_oci_api_key.pem 2048
  openssl rsa -pubout -in aurora_oci_api_key.pem -out aurora_oci_api_key_public.pem
  ```

  Upload `aurora_oci_api_key_public.pem`. The private key `aurora_oci_api_key.pem` is what you give Aurora.

After **Add**, the console shows a **Configuration file preview**. Copy it: it contains the `user`, `fingerprint`, `tenancy` and `region` values Aurora needs. (You can show it again later from the key's **⋮** menu → **View configuration file**.)

A user can hold at most three API keys. Oracle's reference for this step: [Required Keys and OCIDs](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm).

### 6. Pods on OKE

The Oracle Cloud connector runs only `oci` reads: it shows clusters, node pools and node state, and it never connects to a Kubernetes API endpoint. For pods, events and logs, install the [Aurora kubectl agent](./connectors.md#installing-the-kubectl-agent) in each cluster. It runs inside the cluster and connects outbound to Aurora, so it works the same for public and private API endpoints and needs no inbound access. Its Helm chart creates a read-only cluster role (`get`, `list`, `watch`). That role includes Kubernetes Secrets by default: remove `secrets` from `rbac.rules` in the chart's values if Aurora should not be able to read them.

---

## Connect in Aurora

In Aurora, go to **Connectors → Oracle Cloud**. Paste the configuration file preview from step 5 into **Autofill from OCI config** to fill the first fields, then add the private key.

| Field | Required | Where to find it |
|---|---|---|
| Tenancy OCID | Yes | `tenancy=` in the configuration preview; or the **Profile** menu → **Tenancy**, **OCID** |
| User OCID | Yes | `user=` in the configuration preview; or the user's details page, **OCID** |
| Region | Yes | `region=` in the configuration preview. Use the region **identifier**, such as `us-ashburn-1` or `eu-frankfurt-1`, not the three-letter region key (`IAD`, `FRA`). Any region the tenancy is subscribed to works; Aurora finds the others itself |
| Private key | Yes | The private key file from step 5 (its first line is `-----BEGIN PRIVATE KEY-----` or `BEGIN RSA PRIVATE KEY`). Paste it or upload the file |
| Passphrase | Only if the key is encrypted | The passphrase you set when you created the key |
| Fingerprint | No | `fingerprint=` in the configuration preview. Aurora computes the fingerprint from the key itself; if you fill this in, Aurora checks the two match, which catches a key that belongs to a different user or upload |
| Default compartment OCID | No | The compartment Aurora starts in. Defaults to the root compartment. **Required in practice** if your policy is compartment-scoped. Find it under **Identity & Security → Compartments**. To change it later, connect again |

When you select **Connect**, Aurora checks the key format, computes the fingerprint, and makes a signed read-only call to Oracle's Identity API to confirm the key works. It then reads the subscribed regions and compartment names where the policy allows it. Nothing is stored if the key is rejected.

Each Aurora organization connects to one tenancy.

## Network

- **Oracle APIs.** Aurora connects **outbound over HTTPS** to Oracle's public API endpoints (`*.oraclecloud.com`). Nothing in your tenancy needs to accept inbound connections from Aurora for the API.
- **Kubernetes API endpoints.** The Oracle Cloud connector never connects to them. The [kubectl agent](./connectors.md#installing-the-kubectl-agent) runs inside the cluster and connects outbound to Aurora.

## What Aurora stores, and how to revoke it

**Stored**, in Aurora's secrets store (HashiCorp Vault), for your organization:

- The tenancy OCID, user OCID, region, key fingerprint, default compartment, and the subscribed regions and compartment names read at connect time.
- The **private key**. Aurora re-serialises it as an unencrypted PKCS#8 PEM before storing it. If you uploaded an encrypted key, Aurora uses the passphrase once to decrypt it and **does not store the passphrase**; the stored key is then protected by Vault, not by your passphrase.

After reading the connection from Vault, Aurora keeps it, key included, in its internal cache (Redis) for up to five minutes; disconnecting clears that copy.

**Not done:** the key is never shown again in the UI or returned by Aurora's API, never written to an OCI CLI configuration file (`~/.oci/config`), and never logged. When the agent runs an `oci` command, the key is passed to the sandbox that runs the command through its standard input, not on the command line or in a file. While that command runs, the key is in its environment inside the sandbox. A self-hosted Docker Compose installation has no separate sandbox: there the command runs, with the key in its environment, inside Aurora's own container.

**To revoke access**, do both:

1. In Aurora, **Connectors → Oracle Cloud → Disconnect**. This deletes the stored key and connection details. If Aurora reports that the key could not be removed from its secrets store, the connection is gone but a copy of the key is not: step 2 is then what revokes it.
2. In the Oracle console, delete the API key from `aurora-investigator` (user → **API keys**, select the key's checkbox and **Delete**; in the older console, the key's **⋮** menu → **Delete**). **Disconnecting in Aurora does not revoke the key at Oracle**; until you delete it there, the key would still work for anyone who had it.

For an immediate stop at Oracle alone, deleting the API key is enough; deleting or deactivating the user, or removing it from the group, also works.

**To rotate the key**, without a gap:

1. Add a new API key to `aurora-investigator` in Oracle (step 5).
2. In Aurora, open **Connectors → Oracle Cloud** and connect again with the new private key. This replaces the stored key; there is no need to disconnect first.
3. Wait five minutes. A command that was running during step 2 can leave the old key in Aurora's short-lived cache for that long.
4. Delete the old key in Oracle.

A user can hold at most three API keys, so delete old ones as you go.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| "Oracle Cloud rejected the credentials." right after adding the key | The new key has not yet taken effect at Oracle | Wait a few minutes and connect again |
| "Oracle Cloud rejected the credentials.", and waiting does not help | The fingerprint, user OCID or tenancy OCID does not match the key (a key added to a different user, OCIDs copied from another tenancy), or the tenancy is not subscribed to the region entered | Copy all values again from the key's **View configuration file**. Fill in **Fingerprint** so Aurora can tell you whether the key matches. The home region always works |
| "Oracle Cloud rejected the credentials." ending "This server's clock also differs from Oracle's by more than five minutes" | Oracle rejects signed requests from a clock more than five minutes off | On a self-hosted Aurora, fix time synchronisation (NTP) on the Aurora hosts. On the hosted service, contact Aurora support |
| "'IAD' is a region key. Use the region identifier instead, for example us-ashburn-1." | A three-letter region key was entered | Enter the region identifier, such as `us-ashburn-1` |
| "Oracle Cloud's identity endpoint for this region could not be reached. Check the region name, then try again." | The region identifier is well formed but does not exist, usually a typo; or a network fault | Copy `region=` from the configuration file preview |
| "Rate limit exceeded" | Aurora allows five connection attempts a minute and thirty an hour | Wait a minute (or, after many attempts, an hour), check the values, then connect again |
| "That is a public key. Upload the private key file instead …" | The public key (`-----BEGIN PUBLIC KEY-----`) was pasted | Paste the **private** key, the file you downloaded or generated |
| "That key is in OpenSSH format. OCI API keys must be PEM. …" | The key is in OpenSSH format (`-----BEGIN OPENSSH PRIVATE KEY-----`) | Convert a copy to PEM: `ssh-keygen -p -m PEM -f <copy of key>` (this rewrites the file in place), or generate a new key with `openssl` as in step 5 |
| "That is a PuTTY (.ppk) key. …" | The key was saved by PuTTYgen | Export it from PuTTYgen as a PEM private key, or generate a new key as in step 5 |
| "This key's encryption asks for more work to unlock than Aurora accepts. …" | The key was encrypted with scrypt or a very high iteration count | Write an unencrypted copy with `openssl pkey -in <file> -out <new file>` and upload that; Aurora stores the key in Vault either way |
| "This private key is encrypted. Enter its passphrase." | An encrypted key without a passphrase | Enter the passphrase |
| "The passphrase does not decrypt this private key." | The passphrase is wrong for this key | Enter the passphrase set when the key was created |
| "The private key you provided is not the key registered under this fingerprint." | The fingerprint entered belongs to another key | Copy the fingerprint shown next to the key you are using, or leave the field empty |
| `NotAuthorizedOrNotFound` (404) on a resource | Oracle returns the same 404 for "does not exist" and "you are not allowed to see it" | Check the policy has a statement covering that resource type, that the policy is in the right compartment, and that the resource is in a compartment the policy names |
| Empty results | Aurora is looking in the wrong compartment or region | Check the default compartment in Aurora, and the region. With a compartment-scoped policy, the default compartment must be set to that compartment |
| Policy changes do not seem to apply | Oracle can take up to several minutes to apply a new policy outside the home region | Wait a few minutes and retry |

## Limits of v1

- Read-only. Aurora will not create, change or delete anything in Oracle Cloud; it proposes commands for a person to run.
- One tenancy per Aurora organization.
- Authentication by API signing key only (no instance principals, resource principals, OKE workload identity or session tokens). This holds for a self-hosted Aurora running inside Oracle Cloud too.
- Aurora does not run SQL against any database, and sees no sessions or data. What it reads about a database is what Oracle's services record: state, metrics and backups, and, with the optional `dbmgmt-family` and `opsi-family` lines, the SQL statements, plans and reports Database Management and Ops Insights keep.
- No application-level health for Oracle Fusion Applications, E-Business Suite or SAP running on OCI; Aurora sees the infrastructure under them.
- Oracle Cloud alarms are not ingested as incident triggers. Alerts must reach Aurora through a source it already receives, such as Grafana, ServiceNow, PagerDuty or Microsoft Teams.
- No Terraform runs, and no Terraform state, plans or logs from Resource Manager. Stacks and jobs themselves can be read.
- The connector runs only `oci` reads. Pods, events and logs on OKE need the [kubectl agent](./connectors.md#installing-the-kubectl-agent).
- Government and sovereign realms are untested.
