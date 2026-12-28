"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Checkbox } from "@/components/ui/checkbox";
import type { RedisAuth, RedisConnectPayload, RedisInstance } from "@/lib/services/redis";

type Cloud = "aws" | "azure" | "other";

const CLOUDS: { id: Cloud; label: string; port: string; host: string }[] = [
  { id: "aws", label: "AWS", port: "6379", host: "master.orders.abc123.use1.cache.amazonaws.com" },
  { id: "azure", label: "Azure", port: "6380", host: "orders.redis.cache.windows.net" },
  { id: "other", label: "Somewhere else", port: "6379", host: "redis.internal.example.com" },
];

interface FormState {
  cloud: Cloud;
  name: string;
  host: string;
  port: string;
  tls: boolean;
  auth: RedisAuth;
  username: string;
  password: string;
  tenantId: string;
  clientId: string;
  clientSecret: string;
}

const EMPTY: FormState = {
  cloud: "aws", name: "", host: "", port: "6379", tls: true, auth: "password",
  username: "", password: "", tenantId: "", clientId: "", clientSecret: "",
};

function toPayload(form: FormState, changing: boolean): RedisConnectPayload {
  const port = form.port.trim();
  const base = {
    // Changing a saved instance, an emptied name is sent and removes the name. Adding one, a
    // blank name is left out, so naming a saved host and port again keeps the name it has.
    name: form.name.trim() || (changing ? "" : undefined),
    host: form.host.trim(),
    // Text that is not a number goes as typed, so the server refuses it instead of saving a default.
    port: port && Number.isInteger(Number(port)) ? Number(port) : port || undefined,
    tls: form.tls,
  };
  if (form.cloud === "azure" && form.auth === "entra") {
    return {
      ...base, auth: "entra",
      tenantId: form.tenantId.trim(), clientId: form.clientId.trim(), clientSecret: form.clientSecret,
    };
  }
  // An Azure access key has no user name, and the field is not shown: one typed under another cloud is not sent.
  const username = form.cloud === "azure" ? undefined : form.username.trim() || undefined;
  return { ...base, auth: "password", username, password: form.password || undefined };
}

/** The form as it starts when an instance's login is being changed: where it is, but no secret. */
function fromInstance(instance: RedisInstance): FormState {
  const host = instance.host ?? "";
  let cloud: Cloud = "other";
  if (host.endsWith(".amazonaws.com")) cloud = "aws";
  else if (host.endsWith(".windows.net") || host.endsWith(".azure.net") || instance.auth === "entra") cloud = "azure";
  return {
    ...EMPTY, cloud, host, port: String(instance.port ?? ""), name: instance.name ?? "", tls: instance.tls !== false,
    auth: instance.auth ?? "password", username: instance.username ?? "", clientId: instance.clientId ?? "",
  };
}

function Code({ children }: Readonly<{ children: string }>) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(children);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // No clipboard access (an insecure origin): the text is still there to select.
    }
  };
  return (
    <div className="mt-2 rounded bg-muted/60 border p-2 flex items-start gap-2">
      <pre className="flex-1 min-w-0 text-xs leading-relaxed font-mono whitespace-pre-wrap break-words text-foreground">{children}</pre>
      <Button type="button" variant="outline" size="sm" className="shrink-0 h-7 text-xs" onClick={() => void copy()}>
        {copied ? "Copied" : "Copy"}
      </Button>
    </div>
  );
}

function LoginHelp({ cloud, aclRules, open }: Readonly<{ cloud: Cloud; aclRules: string; open: boolean }>) {
  return (
    <details className="text-sm rounded-lg border p-3" open={open}>
      <summary className="cursor-pointer font-medium">Create a read-only login for Aurora</summary>
      <div className="mt-2 space-y-3 text-muted-foreground">
        <p>
          Aurora only sends a fixed set of read commands, and never reads the value under a key. A login limited
          to those commands is a second guard: with it, Redis itself refuses anything else. MULTI and DISCARD are
          in the list only to test whether the login can write; nothing is executed.
        </p>
        {cloud === "aws" && (
          <>
            <p>
              <span className="font-medium text-foreground">ElastiCache.</span> Under User management, create a user
              with a password and the access string below. Add it to a user group, and attach the group to the cache.
              The cache needs in-transit encryption for users to apply.
            </p>
            <Code>{`on ${aclRules}`}</Code>
            <p>
              <span className="font-medium text-foreground">MemoryDB.</span> Create a user with the same access string
              and add it to the cluster&apos;s ACL.
            </p>
            <p>
              An instance that only has an AUTH token has no read-only login: enter the token as the password and
              leave the user name blank.
            </p>
          </>
        )}
        {cloud === "azure" && (
          <>
            <p>
              <span className="font-medium text-foreground">1. An app registration for Aurora.</span> In Microsoft
              Entra ID, under App registrations, create one and add a client secret. Its Overview page shows the
              Directory (tenant) ID and the Application (client) ID asked for below.
            </p>
            <p>
              <span className="font-medium text-foreground">2. Give it access to the instance.</span> On Azure Cache
              for Redis, under Data Access Configuration, create a custom access policy with the permissions below,
              then add the app registration as a Redis user with that policy. The built-in Data Reader policy does
              not work: it cannot read server statistics.
            </p>
            <Code>{aclRules}</Code>
            <p>
              On Azure Managed Redis, under Authentication, add the app registration as a user. Azure gives every
              user full access there, so Aurora will show the login as full-access.
            </p>
            <p>
              An access key always has full access. Use one only where Microsoft Entra ID is not an option.
            </p>
          </>
        )}
        {cloud === "other" && (
          <>
            <p>On the server (Redis 6 or later), with CHOOSE_A_PASSWORD replaced by a password of your choice:</p>
            <Code>{`ACL SETUSER aurora on >CHOOSE_A_PASSWORD ${aclRules}`}</Code>
            <p>Run ACL SAVE, or add the user to your ACL file, so it survives a restart.</p>
          </>
        )}
      </div>
    </details>
  );
}

export function RedisInstanceForm({
  aclRules, busy, instance, helpOpen = false, onSubmit, onCancel,
}: Readonly<{
  aclRules: string;
  busy: boolean;
  /** Set when the login of a saved instance is being changed: its host and port stay as they are. */
  instance?: RedisInstance;
  helpOpen?: boolean;
  /** Resolves to the reason it was refused, or null once saved. */
  onSubmit: (payload: RedisConnectPayload) => Promise<string | null>;
  onCancel?: () => void;
}>) {
  const [form, setForm] = useState<FormState>(() => (instance ? fromInstance(instance) : EMPTY));
  const [error, setError] = useState<string | null>(null);
  const set = (key: keyof FormState) => (event: React.ChangeEvent<HTMLInputElement>) =>
    setForm((prev) => ({ ...prev, [key]: event.target.value }));
  const cloud = CLOUDS.find((c) => c.id === form.cloud) ?? CLOUDS[0];
  const entra = form.cloud === "azure" && form.auth === "entra";
  const submitLabel = instance ? "Save login" : "Add instance";

  const pickCloud = (next: Cloud) =>
    setForm((prev) => {
      const target = CLOUDS.find((c) => c.id === next) ?? CLOUDS[0];
      // The port follows the cloud until someone types their own.
      const untouched = CLOUDS.some((c) => c.port === prev.port.trim()) || !prev.port.trim();
      return {
        ...prev,
        cloud: next,
        port: untouched ? target.port : prev.port,
        auth: next === "azure" ? "entra" : "password",
        tls: next === "azure" ? true : prev.tls,
      };
    });

  const submit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);
    const problem = await onSubmit(toPayload(form, Boolean(instance)));
    if (problem === null) setForm({ ...EMPTY, cloud: form.cloud, port: cloud.port, auth: form.auth });
    else setError(problem);
  };

  return (
    <form className="space-y-4" onSubmit={submit}>
      {instance && (
        <p className="text-sm">
          <span className="font-medium">New login for {instance.displayName}.</span>{" "}
          <span className="text-muted-foreground">Aurora checks it before it replaces the one in use.</span>
        </p>
      )}
      <div className={instance ? "hidden" : "flex flex-col items-start gap-2"}>
        <Label id="redis-cloud-label">Where it runs</Label>
        <div role="radiogroup" aria-labelledby="redis-cloud-label" className="inline-flex rounded-md border p-0.5 gap-0.5">
          {CLOUDS.map((option) => (
            <button key={option.id} type="button" role="radio" aria-checked={form.cloud === option.id}
              onClick={() => pickCloud(option.id)}
              className={`px-3 py-1.5 text-sm rounded ${form.cloud === option.id ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-muted"}`}>
              {option.label}
            </button>
          ))}
        </div>
      </div>

      <div className="grid md:grid-cols-[1fr_7rem] gap-4">
        <div className="space-y-2">
          <Label htmlFor="redis-host">Host</Label>
          <Input id="redis-host" placeholder={cloud.host} value={form.host} onChange={set("host")} required autoComplete="off"
            disabled={Boolean(instance)} />
          {!instance && (
            <p className="text-xs text-muted-foreground">
              {form.cloud === "aws" && "From the cache's details page: the Primary endpoint, or the Configuration endpoint when cluster mode is on (MemoryDB: the Cluster endpoint). Leave off the port."}
              {form.cloud === "azure" && "From the instance's Overview page. Azure Cache for Redis: name.redis.cache.windows.net, port 6380. Azure Managed Redis: name.region.redis.azure.net, port 10000."}
              {form.cloud === "other" && "A host name or IP address Aurora can reach, without the port."}
            </p>
          )}
        </div>
        <div className="space-y-2">
          <Label htmlFor="redis-port">Port</Label>
          <Input id="redis-port" inputMode="numeric" value={form.port} onChange={set("port")} disabled={Boolean(instance)} />
        </div>
      </div>
      {form.cloud === "aws" && !instance && (
        <p className="text-sm">
          ElastiCache and MemoryDB have no public address. Aurora must run in the same VPC or a network connected to it.
        </p>
      )}

      <div className="space-y-2">
        <Label htmlFor="redis-name">Name (optional)</Label>
        <Input id="redis-name" placeholder="orders-cache-prod" maxLength={100} value={form.name} onChange={set("name")} autoComplete="off" />
        <p className="text-xs text-muted-foreground">How this instance is shown, and what an investigation calls it.</p>
      </div>

      {form.cloud === "azure" && (
        <div className="space-y-2">
          <Label id="redis-auth-label">Sign in with</Label>
          <div role="radiogroup" aria-labelledby="redis-auth-label" className="flex flex-col gap-1.5 text-sm">
            {([["entra", "Microsoft Entra ID (an app registration)"], ["password", "An access key"]] as const).map(([value, label]) => (
              <label key={value} className="flex items-center gap-2">
                <input type="radio" name="redis-auth" checked={form.auth === value}
                  onChange={() => setForm((prev) => ({ ...prev, auth: value, tls: value === "entra" ? true : prev.tls }))} />
                {label}
              </label>
            ))}
          </div>
        </div>
      )}

      {/* Above the fields it explains, so an error stays next to the button. */}
      <LoginHelp cloud={form.cloud} aclRules={aclRules} open={helpOpen} />

      {entra ? (
        <>
          <div className="grid md:grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label htmlFor="redis-tenant">Directory (tenant) ID</Label>
              <Input id="redis-tenant" placeholder="00000000-0000-0000-0000-000000000000" value={form.tenantId}
                onChange={set("tenantId")} required autoComplete="off" />
            </div>
            <div className="space-y-2">
              <Label htmlFor="redis-client">Application (client) ID</Label>
              <Input id="redis-client" placeholder="00000000-0000-0000-0000-000000000000" value={form.clientId}
                onChange={set("clientId")} required autoComplete="off" />
            </div>
          </div>
          <div className="space-y-2">
            <Label htmlFor="redis-secret">Client secret</Label>
            <Input id="redis-secret" type="password" autoComplete="new-password" value={form.clientSecret}
              onChange={set("clientSecret")} required />
            <p className="text-xs text-muted-foreground">The secret&apos;s Value, not its Secret ID.</p>
          </div>
        </>
      ) : (
        <div className="grid md:grid-cols-2 gap-4">
          {form.cloud !== "azure" && (
            <div className="space-y-2">
              <Label htmlFor="redis-username">User name</Label>
              <Input id="redis-username" placeholder="aurora" value={form.username} onChange={set("username")} autoComplete="off" />
              <p className="text-xs text-muted-foreground">Leave blank when the instance has one password and no users. Leave both blank when it has no password.</p>
            </div>
          )}
          <div className="space-y-2">
            <Label htmlFor="redis-password">{form.cloud === "azure" ? "Access key" : "Password"}</Label>
            <Input id="redis-password" type="password" autoComplete="new-password" value={form.password}
              onChange={set("password")} required={form.cloud === "azure" || Boolean(form.username.trim())} />
          </div>
        </div>
      )}

      {!entra && (
        <div className="flex items-start gap-2">
          <Checkbox id="redis-tls" checked={form.tls}
            onCheckedChange={(value) => setForm((prev) => ({ ...prev, tls: value === true }))} />
          <div className="grid gap-1">
            <Label htmlFor="redis-tls" className="font-normal">Encrypted connection (TLS)</Label>
            <p className="text-xs text-muted-foreground">
              {form.cloud === "aws"
                ? "Turn this off only for a cache created without in-transit encryption. The password then travels unencrypted inside your network."
                : "Turn this off only if the instance does not accept TLS. The password then travels unencrypted."}
            </p>
          </div>
        </div>
      )}

      {error && (
        <p role="alert" className="text-sm rounded border border-red-300 dark:border-red-800 bg-red-50 dark:bg-red-950/20 p-2 text-red-800 dark:text-red-300 [overflow-wrap:anywhere]">
          {error}
        </p>
      )}
      <div className="flex gap-2 pt-1">
        <Button type="submit" disabled={busy}>{busy ? "Checking the connection…" : submitLabel}</Button>
        {onCancel && <Button type="button" variant="ghost" onClick={onCancel} disabled={busy}>Cancel</Button>}
      </div>
    </form>
  );
}
