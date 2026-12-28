---
id: sso
title: Single Sign-On (SAML) and SCIM
sidebar_label: Single Sign-On (SAML)
---

# Single Sign-On (SAML)

Aurora supports SAML 2.0 single sign-on with any standards-compliant identity provider (IdP): Microsoft Entra ID, Okta, Google Workspace, OneLogin, JumpCloud, Keycloak and others. SSO is configured per organization by an org admin under **Settings → Organization → SSO**.

## How it works

1. A member clicks **Sign in with SSO** and enters their work email.
2. Aurora finds the organization that verified that email's domain and redirects to its IdP.
3. The IdP posts a signed response back to that organization's Assertion Consumer Service (ACS) URL.
4. Aurora verifies the signature with that organization's certificate, then signs the member in. First-time members are created automatically with the organization's default role.

The organization a member joins is decided by **which IdP certificate verified the response**, never by the email they typed. The email's domain must also be verified by that same organization.

Only SP-initiated logins are accepted. To launch Aurora from an IdP dashboard tile (for example Entra's My Apps), set the application's **Sign on URL** to Aurora's Sign on URL; the tile then starts an SP-initiated login.

## Setup

### 1. Register Aurora in your IdP

Create a custom SAML application and copy these values from **Settings → Organization → SSO**:

| Aurora field | Entra ID | Okta | Google Workspace |
|---|---|---|---|
| Identifier (Entity ID) | Identifier (Entity ID) | Audience URI (SP Entity ID) | Service provider details → Entity ID |
| Reply URL (ACS URL) | Reply URL | Single sign-on URL (SP ACS) | Service provider details → ACS URL |
| Sign on URL | Sign on URL (optional) | — | Start URL (optional) |

Assertions must be signed (the default in Entra ID, Okta and Google Workspace). Aurora reads these claims:

- **Email**: the `emailaddress` / `email` / `mail` attribute, or the NameID when it's an email.
- **User ID**: Entra's `objectidentifier` claim when present (immutable), otherwise the NameID.
- **Name**: given name and surname when both are present; otherwise `displayname` / `name`. A `name` claim that is only the given name does not hide the surname. A name already stored in full is not replaced on later logins.

In Entra ID, assign the users or groups who should have access to the application.

### 2. Verify your email domains

Add each domain members sign in with. Aurora shows a DNS TXT record to create:

```
_aurora-sso.example.com  TXT  "aurora-sso-verification=<token>"
```

Click **Verify** once the record has propagated. A domain can only be verified by one organization.

DNS proof is only required when `SSO_ENFORCE_DOMAIN_VERIFICATION=true`; otherwise added domains are trusted immediately. Enable it on any deployment where organizations don't trust each other (multi-tenant, or internet-facing with open sign-up): without it, any org admin can claim any domain and route its users' sign-ins to their own IdP.

### 3. Connect your IdP

Paste the IdP's federation metadata XML (Entra: **SAML Certificates → Federation Metadata XML**), or enter the IdP entity ID, SSO URL and signing certificate manually. Choose the role new members get, turn on **Enable SSO**, and save.

## Requiring SSO

**Require SSO** blocks password sign-in for members whose email is on a verified domain. Admins keep password access as a break-glass path in case the IdP is unavailable.

## Account linking rules

| Situation | Result |
|---|---|
| Returning SSO member | Matched by the IdP's user ID, so email renames don't break login |
| Existing password member of the same org | Linked to their SSO identity on first SSO login |
| Email already belongs to another Aurora org | Refused; accounts are never moved between orgs |
| Email domain not verified by the org | Refused |

## Provisioning with SCIM

With SAML alone, an account is created the first time a person signs in, and it stays after they are unassigned in the IdP. SCIM closes both gaps: the IdP creates the account when you assign someone to the Aurora application and removes it when you unassign them.

### How it behaves

- **Create**: a new account gets the organization's default role (**Role for new members** above). If a member with that email already exists in the organization, the account is linked, not duplicated, and keeps its role. An invitation to that address from this organization is used up either way.
- **Remove**: when the IdP deactivates or deletes a user, Aurora removes the account. An open chat connection closes within a minute, which stops what the person was running in it and signs the browser out; any other browser session ends at its next session check, which happens when the person next uses Aurora. The person's MCP tokens and laptops are revoked, and a pending invitation to their address is expired. Invitations they sent are deleted, so anyone who has not accepted yet needs a new one. Their chats and incidents stay in the organization, and a background investigation that was running for them still saves its result there. Their connectors, cluster agent tokens, actions and the servers they added pass to an admin, so clusters they connected stay connected. Alert webhooks they set up keep delivering: the address pasted into Datadog, Grafana, PagerDuty or another tool does not need changing. There are two exceptions. A CloudWatch address that had not received anything yet: subscribe the SNS topic again with the address an admin's CloudWatch page shows. And Jira: its connection is the person's own sign-in and is deleted with them, so Jira alerts start again once an admin connects Jira. Addresses they added for RCA reports pass to an admin, except their own. One that is neither a member's address nor on a domain the organization has verified is switched off until an admin turns it on again, so a second address of the person who left stops getting reports. Organization settings they were the last to save are kept. Their GitHub App link and the GitHub and GitLab repositories they connected pass to an admin, so pull request review and repository sync carry on. Standing questions they asked on the Monitoring page stay there, marked **Not scheduled**, and are no longer asked on schedule; whoever asks one again becomes its asker, and it runs with their access from then on. A background run that was queued for them and had not started does not start, and an unfinished investigation that ran for them can no longer be continued. Connections made with the person's own sign-in to a provider (a personal OAuth grant) are deleted and need connecting again. The organization's last admin is never removed.
- **No inactive accounts**: Aurora does not keep a deactivated account. Someone who is assigned again gets a new account, without their earlier chats.
- **Sign-in**: while SCIM is on, signing in with SSO or with Slack no longer creates accounts. A person without an account is refused. Members who had an account before SCIM was turned on keep it, and can sign in, until the IdP or an admin removes them.
- **Email domains**: SCIM only creates accounts whose email is on one of the organization's verified domains, as SSO does.
- **Renames and SAML**: when the IdP changes a person's email and their SAML sign-in name was the old email, their next SAML sign-in is matched by the new email. An Aurora password the person had stops working, and so do a password reset code already sent to the old address and a Slack sign-in linked to the account: they sign in with SSO, or reset the password at the new address. Browser sessions already open, and anything created while signed in, are not ended by an email change.
- **Admins**: the IdP cannot change an Aurora admin's email. A renamed `userName` is kept for matching, and the admin's sign-in email stays as it is. When the IdP sends a new email together with other changes, the other changes are saved and the email is not; a request that only changes the email is refused.
- **Turning SCIM off**: Aurora forgets the `userName` and `externalId` the IdP used. If SCIM is turned on again, members are matched by their email.

### Set up Microsoft Entra ID

1. In Aurora, open **Settings → Organization → SSO**, and under **Provision members with SCIM** choose **Turn on and create token**. Copy the **Tenant URL** and the **Secret token**. The token is shown once.
2. In Entra, open the Aurora enterprise application → **Provisioning** → set **Provisioning Mode** to **Automatic**.
3. Under **Admin Credentials**, paste the Tenant URL and the Secret Token, then **Test Connection**.
4. Under **Mappings**, turn off **Provision Microsoft Entra ID Groups**: Aurora has no groups endpoint. Assigning a group to the application still provisions its members as users.
5. Under **Mappings → Provision Microsoft Entra ID Users**, keep `userName`, `active`, `displayName`, `emails[type eq "work"].value` and `externalId`. Aurora also reads `name.givenName` and `name.familyName`: together they are the person's name, unless `displayName` already contains the family name. It ignores every other attribute, so the rest can be removed.
6. Under **Users and groups**, assign the people or groups who should have Aurora accounts, then set **Provisioning Status** to **On**.

Things to know:

- **The account email** is the work email (`mail` in Entra) when Entra sends one, otherwise the `userName` (the user principal name). It must match the email your SAML sign-in sends, and be on a verified domain.
- **Timing**: Entra sends changes on its own schedule (about every 40 minutes), so an assignment or removal reaches Aurora at the next cycle. Use **Provision on demand** to send one user immediately.
- **Nested groups**: Entra provisions the direct members of an assigned group only.
- **Reachability**: Entra calls Aurora, so `<backend URL>/scim/v2` must be reachable from Entra. With the Helm chart's restricted API paths it is published with the other callback routes. For an Aurora that is not reachable from the internet, use Microsoft's provisioning agent for on-premises SCIM applications.
- **The token belongs to the organization**, not to the admin who created it, and stays valid when that admin leaves. Treat it as an admin credential: it can create and remove members and change the email of anyone who is not an admin. Whoever can read mail at an address the token gives a member can sign in as that member. If the token may have leaked, replace it, look for **scim_user_updated** in the audit log, and remove and provision again any member whose email it changed: that ends their sessions and everything made in them. When it gives an address to an account, an invitation another organization had sent to that address is expired; that organization can invite the person again. When it changes a member's email, a waiting invitation to the new address from this organization is expired as well. If the token may have been seen by someone else, choose **Replace token** and paste the new one into the IdP; the old one stops working at once.
- **Turning it off**: **Turn off SCIM** revokes the token. Existing accounts stay, and SSO creates accounts at first sign-in again.

Other IdPs work the same way, whether they change and deactivate a user with a SCIM 2.0 `PATCH` (Entra) or by sending the whole user in a `PUT` (authentik, Okta's custom SCIM applications). The account's email is the address marked `work`; without one, an address marked primary with no type or type `other` (authentik's default); otherwise the `userName`.

## Requirements

- The ACS relies on a `SameSite=None; Secure` cookie, so the backend must be served over HTTPS to use any hosted IdP (Entra ID, Okta, …). Over plain HTTP, only an IdP on the same host as the backend (e.g. a local Keycloak for development) is accepted.

## Not yet supported

Single Logout (SLO), SCIM groups, and mapping IdP groups to Aurora roles.
