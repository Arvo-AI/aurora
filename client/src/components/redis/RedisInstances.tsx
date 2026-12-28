"use client";

import Link from "next/link";
import { Button } from "@/components/ui/button";
import type { RedisInstance } from "@/lib/services/redis";

function Badge({ tone, title, children }: Readonly<{ tone: "green" | "amber" | "red" | "muted"; title?: string; children: React.ReactNode }>) {
  const tones = {
    green: "border-green-300 text-green-800 dark:border-green-800 dark:text-green-400",
    amber: "border-amber-300 text-amber-800 dark:border-amber-800 dark:text-amber-400",
    red: "border-red-300 text-red-700 dark:border-red-800 dark:text-red-400",
    muted: "text-muted-foreground",
  };
  return (
    <span title={title} className={`text-xs rounded border px-2 py-0.5 whitespace-nowrap ${tones[tone]}`}>
      {children}
    </span>
  );
}

/** Azure Managed Redis gives every user full access, so there the login cannot be narrowed. */
function alwaysFullAccess(instance: RedisInstance): boolean {
  return (instance.host ?? "").endsWith(".redis.azure.net");
}

function LoginBadge({ instance }: Readonly<{ instance: RedisInstance }>) {
  if (instance.loginAccess === "read_only") {
    return <Badge tone="green" title="Redis refused every kind of write Aurora offered from this login (keys, streams, scripts). Nothing was written. Commands it did not offer, such as FLUSHALL, are not covered.">Read-only login</Badge>;
  }
  if (instance.loginAccess === "can_write") {
    return alwaysFullAccess(instance)
      ? <Badge tone="muted">Full-access login</Badge>
      : <Badge tone="amber">Login can write</Badge>;
  }
  return <Badge tone="muted" title="Aurora could not tell whether this login can write. It only sends read commands either way.">Login not checked</Badge>;
}

/** What a login that can write means, said on the page: a badge alone reads as an alarm. */
function LoginNote({ instance }: Readonly<{ instance: RedisInstance }>) {
  if (instance.loginAccess !== "can_write") return null;
  return (
    <p className="text-xs text-muted-foreground">
      {alwaysFullAccess(instance)
        ? "Azure Managed Redis gives every user full access. Aurora only sends read commands."
        : "This login is allowed to write. Aurora only sends read commands either way; changing to a read-only login adds a second guard on the Redis side."}
    </p>
  );
}

function describe(instance: RedisInstance): string {
  const address = `${instance.host}:${instance.port}`;
  // An instance saved without a name is already titled by its address.
  const parts = instance.displayName === address ? [] : [address];
  if (instance.version) parts.push(`${instance.engine ?? "Redis"} ${instance.version}`);
  if (instance.mode && instance.mode !== "standalone") parts.push(instance.mode === "cluster" ? "cluster mode" : instance.mode);
  if (instance.tls) parts.push("TLS");
  if (instance.auth === "entra") parts.push("signs in with Microsoft Entra ID");
  else if (instance.username) parts.push(`signs in as ${instance.username}`);
  return parts.join(" · ");
}

function InstanceRow({
  instance, admin, busy, problem, onRemove, onEdit, onCheck,
}: Readonly<{
  instance: RedisInstance; admin: boolean; busy: boolean; problem?: string;
  onRemove: () => void; onEdit: () => void; onCheck: () => void;
}>) {
  if (!instance.allowed) {
    return (
      <div className="border rounded-lg p-4 flex items-center justify-between gap-3">
        <p className="font-medium truncate">{instance.displayName}</p>
        {admin ? (
          <p className="text-xs text-muted-foreground text-right">
            Limited to teams you are not in. Change this in{" "}
            <Link href="/settings?tab=organization" className="text-blue-600 hover:underline">
              Settings, Organization, Access
            </Link>
            .
          </p>
        ) : (
          <Badge tone="muted">Limited to teams you are not in</Badge>
        )}
      </div>
    );
  }
  return (
    <div className="border rounded-lg p-4 space-y-2">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="font-semibold truncate" title={instance.displayName}>{instance.displayName}</p>
          <p className="text-xs text-muted-foreground break-words">
            {describe(instance)}
            {!instance.tls && <span className="text-amber-700 dark:text-amber-400"> · no TLS</span>}
          </p>
        </div>
        <div className="flex items-center gap-2 flex-wrap sm:justify-end">
          {instance.valid === false && <Badge tone="red">Not answering</Badge>}
          {instance.valid === null && <Badge tone="muted">Not checked yet</Badge>}
          <LoginBadge instance={instance} />
          {instance.valid !== true && instance.valid !== undefined && (
            <Button variant="outline" size="sm" onClick={onCheck} disabled={busy}>Check again</Button>
          )}
          <Button variant="outline" size="sm" onClick={onEdit} disabled={busy}>Change login</Button>
          <Button variant="outline" size="sm" onClick={onRemove} disabled={busy}>Remove</Button>
        </div>
      </div>
      <LoginNote instance={instance} />
      {problem && (
        <p role="alert" className="text-sm rounded border border-red-300 dark:border-red-800 bg-red-50 dark:bg-red-950/20 p-2 text-red-800 dark:text-red-300 [overflow-wrap:anywhere]">
          {problem}
        </p>
      )}
      {instance.valid === false && instance.error && (
        <p role="alert" className="text-sm rounded border border-red-300 dark:border-red-800 bg-red-50 dark:bg-red-950/20 p-2 text-red-800 dark:text-red-300 [overflow-wrap:anywhere]">
          {instance.error}
        </p>
      )}
    </div>
  );
}

export function RedisInstances({
  instances, admin, busy, problems, onRemove, onEdit, onCheck,
}: Readonly<{
  instances: RedisInstance[];
  admin: boolean;
  busy: boolean;
  /** Why the last action on an instance was refused, by its id. */
  problems: Record<string, string>;
  onRemove: (instance: RedisInstance) => void;
  onEdit: (instance: RedisInstance) => void;
  onCheck: () => void;
}>) {
  return (
    <div className="space-y-3">
      {instances.map((instance) => (
        <InstanceRow key={instance.accountId} instance={instance} admin={admin} busy={busy}
          problem={problems[instance.accountId]} onRemove={() => onRemove(instance)} onEdit={() => onEdit(instance)}
          onCheck={onCheck} />
      ))}
    </div>
  );
}
