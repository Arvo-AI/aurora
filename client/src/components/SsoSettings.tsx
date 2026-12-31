"use client";

import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Badge } from "@/components/ui/badge";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useToast } from "@/hooks/use-toast";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle, AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { AlertTriangle, Check, Copy, Loader2, Trash2 } from "lucide-react";
import { SsoIdpSetupGuides } from "@/components/SsoIdpSetupGuides";

type SsoDomain = {
  id: string;
  domain: string;
  verified: boolean;
  dnsRecord: { name: string; value: string };
};

type SsoConfig = {
  idpEntityId: string;
  idpSsoUrl: string;
  idpX509Cert: string;
  defaultRole: string;
  enabled: boolean;
  requireSso: boolean;
};

type ScimStatus = {
  enabled: boolean;
  createdAt: string | null;
  lastUsedAt: string | null;
  baseUrl: string;
};

type SsoSettingsResponse = {
  scim: ScimStatus;
  config: SsoConfig | null;
  domains: SsoDomain[];
  serviceProvider: { entityId: string; acsUrl: string; loginUrl: string; metadataUrl: string };
  domainVerificationRequired: boolean;
};

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || "Request failed");
  return data as T;
}

type CopyFieldProps = Readonly<{
  label: string;
  value: string;
  /** Short name for the copy button, e.g. "secret token". Defaults to the label. */
  copyName?: string;
  /** Focus the field with its text selected when it appears. */
  selectOnMount?: boolean;
}>;

function CopyField({ label, value, copyName, selectOnMount }: CopyFieldProps) {
  const id = useId();
  const input = useRef<HTMLInputElement>(null);
  // What was copied, not only that something was: a replaced token is a new value, not yet copied.
  const [copyResult, setCopyResult] = useState<{ value: string; state: "copied" | "failed" } | null>(null);
  const copyState = copyResult?.value === value ? copyResult.state : "idle";

  useEffect(() => {
    if (!selectOnMount) return;
    input.current?.focus();
    input.current?.select();
  }, [selectOnMount, value]);

  const copy = () => {
    // No clipboard API on a page served over plain http: say so, don't throw.
    const copied = navigator.clipboard ? navigator.clipboard.writeText(value) : Promise.reject(new Error("no clipboard"));
    copied.then(
      () => setCopyResult({ value, state: "copied" }),
      () => {
        setCopyResult({ value, state: "failed" });
        input.current?.focus();
        input.current?.select();
      },
    );
  };

  return (
    <div className="space-y-1">
      <Label htmlFor={id} className="text-xs text-muted-foreground">{label}</Label>
      <div className="flex gap-2">
        <Input ref={input} id={id} readOnly value={value} autoComplete="off" spellCheck={false}
          onFocus={(e) => e.currentTarget.select()} className="font-mono text-xs h-8" />
        <Button
          variant="outline"
          size="sm"
          className="h-8 w-8 p-0 shrink-0"
          aria-label={`Copy ${copyName ?? label}`}
          title={`Copy ${copyName ?? label}`}
          onClick={copy}
        >
          {copyState === "copied" ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
        </Button>
      </div>
      {/* Next to the field, not in a toast: for a value shown once the answer has to stay visible. */}
      <output className="block text-xs text-muted-foreground empty:hidden">
        {copyState === "copied" && "Copied."}
        {copyState === "failed" && "Couldn't copy. The text is selected: press Ctrl+C (⌘C on a Mac)."}
      </output>
    </div>
  );
}

// The backend sends UTC timestamps without a zone.
function formatUtc(value: string): string {
  const date = new Date(value.endsWith("Z") ? value : `${value}Z`);
  return date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

const SCIM_DOCS_URL = "https://arvo-ai.github.io/aurora/docs/configuration/sso#provisioning-with-scim";

function Warning({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <p className="flex gap-2 text-xs text-amber-600 dark:text-amber-400">
      <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" aria-hidden />
      <span>{children}</span>
    </p>
  );
}

function scimBadge(scim: ScimStatus) {
  // One line always: on a narrow screen the badge moves below the heading instead of wrapping inside its pill.
  const oneLine = "whitespace-nowrap";
  if (!scim.enabled) return <Badge variant="outline" className={oneLine}>Off</Badge>;
  // A token alone provisions nobody: say "On" once the identity provider has called.
  if (!scim.lastUsedAt) return <Badge variant="outline" className={oneLine}>Waiting for identity provider</Badge>;
  return <Badge className={oneLine}>On</Badge>;
}

type ScimCardProps = Readonly<{
  scim: ScimStatus;
  ssoEnabled: boolean;
  hasVerifiedDomain: boolean;
  onChange: (scim: ScimStatus) => void;
}>;

function ScimCard({ scim, ssoEnabled, hasVerifiedDomain, onChange }: ScimCardProps) {
  const { toast } = useToast();
  const [busy, setBusy] = useState(false);
  // Held in memory only: the backend keeps a digest and cannot show it again.
  const [token, setToken] = useState<string | null>(null);
  const turnOnButton = useRef<HTMLButtonElement>(null);
  const [justTurnedOff, setJustTurnedOff] = useState(false);

  // The button that was focused is gone after turning off; put focus on the one that replaced it.
  useEffect(() => {
    if (justTurnedOff) turnOnButton.current?.focus();
  }, [justTurnedOff]);

  const generate = async () => {
    setBusy(true);
    setJustTurnedOff(false);
    try {
      const res = await api<{ token: string; scim: ScimStatus }>("/api/orgs/sso/scim/token", { method: "POST" });
      setToken(res.token);
      onChange(res.scim);
    } catch (e) {
      toast({ title: "Couldn't create the SCIM token", description: (e as Error).message, variant: "destructive" });
    } finally {
      setBusy(false);
    }
  };

  const turnOff = async () => {
    setBusy(true);
    try {
      const res = await api<{ scim: ScimStatus }>("/api/orgs/sso/scim/token", { method: "DELETE" });
      setToken(null);
      onChange(res.scim);
      setJustTurnedOff(true);
      toast({ title: "SCIM provisioning turned off" });
    } catch (e) {
      toast({ title: "Couldn't turn off SCIM", description: (e as Error).message, variant: "destructive" });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <CardContent className="pt-6 space-y-4">
        <div>
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <h3 className="font-semibold">4. Provision members with SCIM (optional)</h3>
            {scimBadge(scim)}
          </div>
          <p className="text-xs text-muted-foreground mt-1">
            Your identity provider creates an Aurora account when you assign someone to the Aurora application, and
            deletes it when you unassign them. A deleted account cannot be restored: someone assigned again starts
            with a new one. New accounts get the role chosen in step 3. People who already have an account keep it
            and their role, and the last admin is never removed.
          </p>
          <p className="text-xs text-muted-foreground mt-1">
            While SCIM is on, signing in with SSO or Slack no longer creates accounts, so someone without an account cannot
            sign in. <a href={SCIM_DOCS_URL} target="_blank" rel="noreferrer" className="underline">SCIM setup guide</a>
          </p>
        </div>

        {!hasVerifiedDomain && (
          <Warning>
            No verified domain (step 2). SCIM only creates accounts whose email is on a verified domain, so your
            identity provider&apos;s requests are refused until you verify one.
          </Warning>
        )}
        {!ssoEnabled && (
          <Warning>
            SSO is not enabled yet (step 3). Provisioned members sign in with SSO, so they will not be able to sign
            in until you enable it.
          </Warning>
        )}
        {scim.enabled && scim.baseUrl.startsWith("http://") && (
          <Warning>
            This Tenant URL is not https. Microsoft Entra ID only calls https addresses, so serve Aurora&apos;s
            backend over https before connecting it.
          </Warning>
        )}

        {scim.enabled && (
          <>
            <CopyField label="Tenant URL — Entra: Provisioning → Tenant URL" copyName="Tenant URL" value={scim.baseUrl} />
            {token ? (
              <div className="space-y-2">
                <CopyField label="Secret token — Entra: Provisioning → Secret Token" copyName="secret token"
                  value={token} selectOnMount />
                <div className="rounded-md border border-amber-500/40 bg-amber-500/10 p-3">
                  <Warning>
                    Copy this token now. It is shown only once: if you leave this page before copying it, use
                    Replace token to get a new one.
                  </Warning>
                </div>
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">
                Token created {scim.createdAt ? formatUtc(scim.createdAt) : "earlier"}.{" "}
                {scim.lastUsedAt
                  ? `Last request from your identity provider: ${formatUtc(scim.lastUsedAt)}.`
                  : "Your identity provider has not connected yet."}{" "}
                The token is not shown again. If it is lost, Replace token creates a new one.
              </p>
            )}
            <p className="text-xs text-muted-foreground">
              In Entra: Enterprise application → Provisioning → Provisioning Mode: Automatic → paste both values →
              Test Connection → Save, then assign users or groups.
            </p>
          </>
        )}

        <div className="flex justify-end gap-2">
          {!scim.enabled && (
            <Button ref={turnOnButton} size="sm" onClick={generate} disabled={busy}>
              {busy && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}Turn on and create token
            </Button>
          )}
          {scim.enabled && (
            <>
              <AlertDialog>
                <AlertDialogTrigger asChild>
                  <Button size="sm" variant="ghost" className="text-destructive hover:text-destructive" disabled={busy}>
                    Turn off SCIM
                  </Button>
                </AlertDialogTrigger>
                <AlertDialogContent>
                  <AlertDialogHeader>
                    <AlertDialogTitle>Turn off SCIM provisioning?</AlertDialogTitle>
                    <AlertDialogDescription>
                      The token is deleted, so your identity provider can no longer create or remove accounts. People
                      you remove in the identity provider afterwards keep their Aurora account until you remove them
                      here. Existing accounts stay, and signing in with SSO creates accounts again. Turning SCIM back
                      on needs a new token.
                    </AlertDialogDescription>
                  </AlertDialogHeader>
                  <AlertDialogFooter>
                    <AlertDialogCancel>Cancel</AlertDialogCancel>
                    <AlertDialogAction onClick={turnOff}
                      className="bg-destructive text-destructive-foreground hover:bg-destructive/90">
                      Turn off SCIM
                    </AlertDialogAction>
                  </AlertDialogFooter>
                </AlertDialogContent>
              </AlertDialog>
              <AlertDialog>
                <AlertDialogTrigger asChild>
                  <Button size="sm" variant="outline" disabled={busy}>Replace token</Button>
                </AlertDialogTrigger>
                <AlertDialogContent>
                  <AlertDialogHeader>
                    <AlertDialogTitle>Replace the SCIM token?</AlertDialogTitle>
                    <AlertDialogDescription>
                      The current token stops working at once. Provisioning fails until you paste the new token into
                      your identity provider.
                    </AlertDialogDescription>
                  </AlertDialogHeader>
                  <AlertDialogFooter>
                    <AlertDialogCancel>Cancel</AlertDialogCancel>
                    <AlertDialogAction onClick={generate}>Replace token</AlertDialogAction>
                  </AlertDialogFooter>
                </AlertDialogContent>
              </AlertDialog>
            </>
          )}
        </div>
      </CardContent>
    </Card>
  );
}

export function SsoSettings() {
  const { toast } = useToast();
  const [data, setData] = useState<SsoSettingsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [busyDomain, setBusyDomain] = useState<string | null>(null);
  const [newDomain, setNewDomain] = useState("");

  const [metadataXml, setMetadataXml] = useState("");
  const [entityId, setEntityId] = useState("");
  const [ssoUrl, setSsoUrl] = useState("");
  const [cert, setCert] = useState("");
  const [defaultRole, setDefaultRole] = useState("viewer");
  const [enabled, setEnabled] = useState(false);
  const [requireSso, setRequireSso] = useState(false);

  const applyResponse = useCallback((res: SsoSettingsResponse) => {
    setData(res);
    if (res.config) {
      setEntityId(res.config.idpEntityId);
      setSsoUrl(res.config.idpSsoUrl);
      setCert(res.config.idpX509Cert);
      setDefaultRole(res.config.defaultRole);
      setEnabled(res.config.enabled);
      setRequireSso(res.config.requireSso);
    }
  }, []);

  useEffect(() => {
    api<SsoSettingsResponse>("/api/orgs/sso")
      .then(applyResponse)
      .catch((e: Error) => toast({ title: "Failed to load SSO settings", description: e.message, variant: "destructive" }))
      .finally(() => setLoading(false));
  }, [applyResponse, toast]);

  const save = async () => {
    setSaving(true);
    try {
      // Pasted metadata wins; otherwise send the individual fields
      const idp = metadataXml.trim()
        ? { idpMetadataXml: metadataXml }
        : { idpEntityId: entityId, idpSsoUrl: ssoUrl, idpX509Cert: cert };
      const res = await api<SsoSettingsResponse>("/api/orgs/sso", {
        method: "PUT",
        body: JSON.stringify({ ...idp, defaultRole, enabled, requireSso: enabled && requireSso }),
      });
      applyResponse(res);
      setMetadataXml("");
      toast({ title: "SSO settings saved" });
    } catch (e) {
      toast({ title: "Couldn't save SSO settings", description: (e as Error).message, variant: "destructive" });
    } finally {
      setSaving(false);
    }
  };

  const domainAction = async (key: string, path: string, init: RequestInit, success: string) => {
    setBusyDomain(key);
    try {
      const res = await api<{ domains: SsoDomain[] }>(path, init);
      setData((prev) => (prev ? { ...prev, domains: res.domains } : prev));
      toast({ title: success });
      return true;
    } catch (e) {
      toast({ title: "Domain update failed", description: (e as Error).message, variant: "destructive" });
      return false;
    } finally {
      setBusyDomain(null);
    }
  };

  if (loading) {
    return <div className="flex items-center gap-2 text-sm text-muted-foreground"><Loader2 className="h-4 w-4 animate-spin" />Loading...</div>;
  }
  if (!data) return null;

  const sp = data.serviceProvider;
  const hasVerifiedDomain = data.domains.some((d) => d.verified);

  return (
    <div className="space-y-6 max-w-3xl">
      <p className="text-sm text-muted-foreground">
        Let members sign in with your identity provider (SAML), such as Microsoft Entra ID, Okta or Google Workspace.
      </p>

      <Card>
        <CardContent className="pt-6 space-y-4">
          <div>
            <h3 className="font-semibold">1. Register Aurora in your identity provider</h3>
            <p className="text-xs text-muted-foreground mt-1">
              Create a SAML application in your IdP, then copy these values into it (or import the metadata URL).
            </p>
          </div>
          <SsoIdpSetupGuides />
          <div className="space-y-3 pt-1">
            <p className="text-xs font-medium text-muted-foreground">Aurora service provider values</p>
            <CopyField label="Identifier (Entity ID) — Entra: Identifier" value={sp.entityId} />
            <CopyField label="Reply URL (ACS) — Entra: Reply URL; SAML post-back (not OAuth Redirect URI)" value={sp.acsUrl} />
            <CopyField label="Sign on URL — optional; Entra My Apps tile" value={sp.loginUrl} />
            <CopyField label="Metadata URL — optional; import all SP fields at once" value={sp.metadataUrl} />
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardContent className="pt-6 space-y-4">
          <div>
            <h3 className="font-semibold">2. Verify your email domains</h3>
            <p className="text-xs text-muted-foreground mt-1">
              Members whose email is on a verified domain are routed to your identity provider.
              {data.domainVerificationRequired && " Prove ownership by adding a DNS TXT record."}
            </p>
          </div>
          <form
            className="flex gap-2"
            onSubmit={async (e) => {
              e.preventDefault();
              const ok = await domainAction("new", "/api/orgs/sso/domains", { method: "POST", body: JSON.stringify({ domain: newDomain }) }, "Domain added");
              if (ok) setNewDomain("");
            }}
          >
            <Input value={newDomain} onChange={(e) => setNewDomain(e.target.value)} placeholder="example.com" className="h-8 text-sm" />
            <Button type="submit" size="sm" className="h-8" disabled={!newDomain.trim() || busyDomain === "new"}>Add domain</Button>
          </form>
          {data.domains.length === 0 && <p className="text-xs text-muted-foreground">No domains yet.</p>}
          <div className="divide-y divide-border rounded-md border">
            {data.domains.map((d) => (
              <div key={d.id} className="p-3 space-y-2">
                <div className="flex items-center gap-2">
                  <span className="font-mono text-sm flex-1">{d.domain}</span>
                  {d.verified ? <Badge>Verified</Badge> : <Badge variant="outline">Pending</Badge>}
                  {!d.verified && (
                    <Button size="sm" variant="outline" className="h-7 text-xs" disabled={busyDomain === d.id}
                      onClick={() => domainAction(d.id, `/api/orgs/sso/domains/${d.id}/verify`, { method: "POST" }, "Domain verified")}>
                      {busyDomain === d.id ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : "Verify"}
                    </Button>
                  )}
                  <Button size="sm" variant="ghost" className="h-7 w-7 p-0 text-muted-foreground hover:text-destructive" aria-label={`Remove ${d.domain}`}
                    disabled={busyDomain === d.id}
                    onClick={() => domainAction(d.id, `/api/orgs/sso/domains/${d.id}`, { method: "DELETE" }, "Domain removed")}>
                    <Trash2 className="h-3.5 w-3.5" />
                  </Button>
                </div>
                {!d.verified && (
                  <div className="grid gap-2 sm:grid-cols-2">
                    <CopyField label="TXT record name" value={d.dnsRecord.name} />
                    <CopyField label="TXT record value" value={d.dnsRecord.value} />
                  </div>
                )}
              </div>
            ))}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardContent className="pt-6 space-y-4">
          <div>
            <h3 className="font-semibold">3. Connect your identity provider</h3>
            <p className="text-xs text-muted-foreground mt-1">
              Paste the federation metadata XML from your identity provider, or fill in the fields below.
            </p>
          </div>
          <div className="space-y-1">
            <Label className="text-xs">Federation metadata XML</Label>
            <Textarea value={metadataXml} onChange={(e) => setMetadataXml(e.target.value)} rows={4}
              placeholder="<EntityDescriptor ...>" className="font-mono text-xs" />
          </div>
          <div className="grid gap-3">
            <div className="space-y-1">
              <Label className="text-xs">IdP Entity ID (Issuer)</Label>
              <Input value={entityId} onChange={(e) => setEntityId(e.target.value)} disabled={!!metadataXml.trim()} className="h-8 text-xs font-mono" />
            </div>
            <div className="space-y-1">
              <Label className="text-xs">IdP SSO URL (Login URL)</Label>
              <Input value={ssoUrl} onChange={(e) => setSsoUrl(e.target.value)} disabled={!!metadataXml.trim()} className="h-8 text-xs font-mono" />
            </div>
            <div className="space-y-1">
              <Label className="text-xs">Signing certificate (PEM or Base64)</Label>
              <Textarea value={cert} onChange={(e) => setCert(e.target.value)} disabled={!!metadataXml.trim()} rows={3} className="font-mono text-xs" />
            </div>
          </div>
          <div className="space-y-1">
            <Label className="text-xs">Role for new members</Label>
            <Select value={defaultRole} onValueChange={setDefaultRole}>
              <SelectTrigger className="h-8 w-40 text-sm"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="viewer">Viewer</SelectItem>
                <SelectItem value="editor">Editor</SelectItem>
                <SelectItem value="admin">Admin</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="flex items-center justify-between rounded-md border p-3">
            <div>
              <p className="text-sm font-medium">Enable SSO</p>
              <p className="text-xs text-muted-foreground">
                {hasVerifiedDomain ? "Members can sign in with SSO." : "Verify at least one domain so members can be routed to SSO."}
              </p>
            </div>
            <Switch checked={enabled} onCheckedChange={(v) => { setEnabled(v); if (!v) setRequireSso(false); }} aria-label="Enable SSO" />
          </div>
          <div className="flex items-center justify-between rounded-md border p-3">
            <div>
              <p className="text-sm font-medium">Require SSO</p>
              <p className="text-xs text-muted-foreground">
                Block password sign-in for members on verified domains. Admins keep password access in case the identity provider is unavailable.
              </p>
            </div>
            <Switch checked={requireSso} disabled={!enabled} onCheckedChange={setRequireSso} aria-label="Require SSO" />
          </div>
          <div className="flex justify-end">
            <Button onClick={save} disabled={saving}>
              {saving && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}Save
            </Button>
          </div>
        </CardContent>
      </Card>

      <ScimCard scim={data.scim} ssoEnabled={!!data.config?.enabled} hasVerifiedDomain={hasVerifiedDomain} onChange={(scim) => setData((prev) => (prev ? { ...prev, scim } : prev))} />
    </div>
  );
}
