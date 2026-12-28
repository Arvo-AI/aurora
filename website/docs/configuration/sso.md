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

- **Create**: a new account gets the organization's default role (**Role for new members** above). If a member with that email already exists in the organization, the account is linked, not duplicated, and keeps its role.
- **Remove**: when the IdP deactivates or deletes a user, Aurora removes the account. Open sessions end within a minute, and the person's MCP tokens and laptops are revoked. Their chats and incidents stay in the organization, and their connectors and actions pass to an admin. The organization's last admin is never removed.
- **No inactive accounts**: Aurora does not keep a deactivated account. Someone who is assigned again gets a new account, without their earlier chats.
- **Sign-in**: while SCIM is on, SSO no longer creates accounts at first sign-in. A person the IdP has not provisioned is refused.
- **Email domains**: SCIM only creates accounts whose email is on one of the organization's verified domains, as SSO does.

### Set up Microsoft Entra ID

1. In Aurora, open **Settings → Organization → SSO**, and under **Provision members with SCIM** choose **Turn on and create token**. Copy the **Tenant URL** and the **Secret token**. The token is shown once.
2. In Entra, open the Aurora enterprise application → **Provisioning** → set **Provisioning Mode** to **Automatic**.
3. Under **Admin Credentials**, paste the Tenant URL and the Secret Token, then **Test Connection**.
4. Under **Mappings**, turn off **Provision Microsoft Entra ID Groups**: Aurora has no groups endpoint. Assigning a group to the application still provisions its members as users.
5. Under **Mappings → Provision Microsoft Entra ID Users**, keep `userName`, `active`, `displayName`, `emails[type eq "work"].value` and `externalId`. Aurora ignores every other attribute, so the rest can be removed.
6. Under **Users and groups**, assign the people or groups who should have Aurora accounts, then set **Provisioning Status** to **On**.

Things to know:

- **The account email** is the work email (`mail` in Entra) when Entra sends one, otherwise the `userName` (the user principal name). It must match the email your SAML sign-in sends, and be on a verified domain.
- **Timing**: Entra sends changes on its own schedule (about every 40 minutes), so an assignment or removal reaches Aurora at the next cycle. Use **Provision on demand** to send one user immediately.
- **Nested groups**: Entra provisions the direct members of an assigned group only.
- **Reachability**: Entra calls Aurora, so `<backend URL>/scim/v2` must be reachable from Entra. With the Helm chart's restricted API paths it is published with the other callback routes. For an Aurora that is not reachable from the internet, use Microsoft's provisioning agent for on-premises SCIM applications.
- **Turning it off**: **Turn off SCIM** revokes the token. Existing accounts stay, and SSO creates accounts at first sign-in again.

Other IdPs that send SCIM 2.0 `PATCH` requests work the same way. `PUT` is not supported.

## Requirements

- The ACS relies on a `SameSite=None; Secure` cookie, so the backend must be served over HTTPS to use any hosted IdP (Entra ID, Okta, …). Over plain HTTP, only an IdP on the same host as the backend (e.g. a local Keycloak for development) is accepted.

## Not yet supported

Single Logout (SLO), SCIM groups, and mapping IdP groups to Aurora roles.
