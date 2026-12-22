"use client";

import { useState } from "react";
import Link from "next/link";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Checkbox } from "@/components/ui/checkbox";
import { DisconnectConfirmDialog } from "@/components/ui/disconnect-confirm-dialog";
import type { SQLServerConnectPayload, SQLServerDatabase } from "@/lib/services/sqlserver";

const LOGIN_SQL = `CREATE LOGIN aurora_reader WITH PASSWORD = '<password>';
USE <database>;
CREATE USER aurora_reader FOR LOGIN aurora_reader;
ALTER ROLE db_datareader ADD MEMBER aurora_reader;
-- Sessions, waits and blocking (DMVs):
USE master;
GRANT VIEW SERVER STATE TO aurora_reader;`;

interface FormState {
  name: string;
  host: string;
  port: string;
  database: string;
  username: string;
  password: string;
  trustServerCertificate: boolean;
  timeoutSeconds: string;
  rowLimit: string;
}

const EMPTY: FormState = {
  name: "", host: "", port: "1433", database: "", username: "", password: "",
  trustServerCertificate: false, timeoutSeconds: "30", rowLimit: "500",
};

function fromDatabase(db: SQLServerDatabase): FormState {
  return {
    name: db.name ?? "",
    host: db.host ?? "",
    port: String(db.port ?? 1433),
    database: db.database ?? "",
    username: db.username ?? "",
    password: "",
    trustServerCertificate: Boolean(db.trustServerCertificate),
    timeoutSeconds: String(db.timeoutSeconds ?? 30),
    rowLimit: String(db.rowLimit ?? 500),
  };
}

function toPayload(form: FormState): SQLServerConnectPayload {
  // Text that is not a whole number goes as typed, so the server refuses it with
  // the allowed range rather than taking it for blank and saving its default.
  const number = (value: string) => {
    const text = value.trim();
    if (!text) return undefined;
    const parsed = Number(text);
    return Number.isInteger(parsed) ? parsed : text;
  };
  return {
    name: form.name.trim() || undefined,
    host: form.host.trim(),
    port: number(form.port),
    database: form.database.trim(),
    username: form.username.trim(),
    password: form.password || undefined,
    trustServerCertificate: form.trustServerCertificate,
    timeoutSeconds: number(form.timeoutSeconds),
    rowLimit: number(form.rowLimit),
  };
}

function DatabaseForm({
  initial,
  editing,
  busy,
  onSubmit,
  onCancel,
}: Readonly<{
  initial: FormState;
  editing: boolean;
  busy: boolean;
  onSubmit: (payload: SQLServerConnectPayload) => Promise<string | null>;
  onCancel?: () => void;
}>) {
  const [form, setForm] = useState<FormState>(initial);
  const [error, setError] = useState<string | null>(null);
  const set = (key: keyof FormState) => (event: React.ChangeEvent<HTMLInputElement>) =>
    setForm((prev) => ({ ...prev, [key]: event.target.value }));

  const submit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);
    const problem = await onSubmit(toPayload(form));
    if (problem === null) setForm(EMPTY);
    else setError(problem);
  };

  const submitLabel = editing ? "Save changes" : "Add database";
  return (
    <form className="space-y-4" onSubmit={submit}>
      <div className="grid md:grid-cols-[1fr_7rem] gap-4">
        <div className="space-y-2">
          <Label htmlFor="sql-host">Host</Label>
          <Input id="sql-host" placeholder="orders.abc123.eu-west-1.rds.amazonaws.com" value={form.host}
            onChange={set("host")} required disabled={editing} autoComplete="off" />
        </div>
        <div className="space-y-2">
          <Label htmlFor="sql-port">Port</Label>
          <Input id="sql-port" inputMode="numeric" value={form.port} onChange={set("port")} disabled={editing} />
        </div>
      </div>
      <div className="grid md:grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor="sql-database">Database</Label>
          <Input id="sql-database" placeholder="orders" value={form.database} onChange={set("database")}
            required disabled={editing} autoComplete="off" />
        </div>
        <div className="space-y-2">
          <Label htmlFor="sql-name">Name (optional)</Label>
          <Input id="sql-name" placeholder="orders-prod" maxLength={100} value={form.name} onChange={set("name")}
            autoComplete="off" />
        </div>
      </div>
      <div className="grid md:grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor="sql-login">Login</Label>
          <Input id="sql-login" placeholder="aurora_reader" value={form.username} onChange={set("username")}
            required autoComplete="off" />
        </div>
        <div className="space-y-2">
          <Label htmlFor="sql-password">Password</Label>
          <Input id="sql-password" type="password" autoComplete="new-password" value={form.password}
            onChange={set("password")} required={!editing}
            placeholder={editing ? "Leave blank to keep the saved one" : undefined} />
        </div>
      </div>
      <div className="grid md:grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor="sql-timeout">Time limit per query (seconds)</Label>
          <Input id="sql-timeout" inputMode="numeric" value={form.timeoutSeconds} onChange={set("timeoutSeconds")} />
        </div>
        <div className="space-y-2">
          <Label htmlFor="sql-rows">Most rows returned</Label>
          <Input id="sql-rows" inputMode="numeric" value={form.rowLimit} onChange={set("rowLimit")} />
        </div>
      </div>
      <div className="flex items-start gap-2">
        <Checkbox id="sql-trust" checked={form.trustServerCertificate}
          onCheckedChange={(value) => setForm((prev) => ({ ...prev, trustServerCertificate: value === true }))} />
        <div className="grid gap-1">
          <Label htmlFor="sql-trust" className="font-normal">Trust the server certificate</Label>
          <p className="text-xs text-muted-foreground">
            The connection is always encrypted. Turn this on only if connecting fails because the certificate
            cannot be verified, as it often does on Amazon RDS and on SQL Server on a VM.
          </p>
        </div>
      </div>
      {error && (
        <p role="alert" className="text-sm rounded border border-red-300 dark:border-red-800 bg-red-50 dark:bg-red-950/20 p-2 text-red-800 dark:text-red-300">
          {error}
        </p>
      )}
      <div className="flex gap-2 pt-1">
        <Button type="submit" disabled={busy}>
          {busy ? "Checking the connection…" : submitLabel}
        </Button>
        {onCancel && (
          <Button type="button" variant="ghost" onClick={onCancel} disabled={busy}>Cancel</Button>
        )}
      </div>
    </form>
  );
}

function DatabaseRow({
  db, admin, busy, onEdit, onRemove,
}: Readonly<{ db: SQLServerDatabase; admin: boolean; busy: boolean; onEdit: () => void; onRemove: () => void }>) {
  if (!db.allowed) {
    return (
      <div className="border rounded-lg p-4 flex items-center justify-between gap-3">
        <p className="font-medium truncate">{db.displayName}</p>
        {admin ? (
          <p className="text-xs text-muted-foreground text-right">
            Not granted to your team yet. Choose who can use it in{" "}
            <Link href="/settings?tab=organization" className="text-blue-600 hover:underline">
              Settings, Organization, Access
            </Link>
            .
          </p>
        ) : (
          <span className="text-xs rounded border px-2 py-0.5 text-muted-foreground shrink-0">Not granted to your team</span>
        )}
      </div>
    );
  }
  return (
    <div className="border rounded-lg p-4 space-y-2">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="font-semibold truncate">{db.displayName}</p>
          <p className="text-xs text-muted-foreground truncate">
            {db.database} on {db.host}:{db.port} · login {db.username}
            {db.version ? ` · SQL Server ${db.version}` : ""}
          </p>
          <p className="text-xs text-muted-foreground">
            Stops a query after {db.timeoutSeconds}s and returns at most {db.rowLimit} rows
            {db.trustServerCertificate ? " · certificate not verified" : ""}
          </p>
        </div>
        <div className="flex gap-2 shrink-0">
          <Button variant="outline" size="sm" onClick={onEdit} disabled={busy}>Edit</Button>
          <Button variant="outline" size="sm" onClick={onRemove} disabled={busy}>Remove</Button>
        </div>
      </div>
    </div>
  );
}

export function SQLServerDatabases({
  databases, admin, busy, onSave, onRemove,
}: Readonly<{
  databases: SQLServerDatabase[];
  admin: boolean;
  busy: boolean;
  onSave: (payload: SQLServerConnectPayload) => Promise<string | null>;
  onRemove: (db: SQLServerDatabase) => Promise<void>;
}>) {
  const [editing, setEditing] = useState<SQLServerDatabase | null>(null);
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<SQLServerDatabase | null>(null);
  const empty = databases.length === 0;
  const showAdd = empty || adding;

  return (
    <Card>
      <CardHeader>
        <CardTitle>Databases</CardTitle>
        <CardDescription>
          Aurora connects on the SQL Server port, so the same form works for Azure SQL, Amazon RDS and SQL Server on a VM.
          The password is stored in Vault.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {databases.map((db) =>
          editing?.accountId === db.accountId ? (
            <div key={db.accountId} className="border rounded-lg p-4">
              <DatabaseForm initial={fromDatabase(db)} editing busy={busy}
                onSubmit={async (payload) => {
                  const problem = await onSave(payload);
                  if (problem === null) setEditing(null);
                  return problem;
                }}
                onCancel={() => setEditing(null)} />
            </div>
          ) : (
            <DatabaseRow key={db.accountId} db={db} admin={admin} busy={busy}
              onEdit={() => { setAdding(false); setEditing(db); }}
              onRemove={() => setRemoving(db)} />
          ),
        )}

        {showAdd ? (
          <div className={empty ? "space-y-4" : "border rounded-lg p-4 space-y-4"}>
            <details className="text-sm" open={empty}>
              <summary className="cursor-pointer font-medium">Create a read-only login for Aurora</summary>
              <p className="text-muted-foreground mt-2">
                Aurora only runs the queries you approve below. A login that can only read is a second guard.
                Run this as an administrator, on the server:
              </p>
              <pre className="mt-2 rounded bg-muted/60 border p-2 overflow-auto text-[11px] leading-snug font-mono">{LOGIN_SQL}</pre>
              <p className="text-muted-foreground mt-2">
                On Azure SQL Database, create the user in the database itself and grant VIEW DATABASE STATE instead
                of VIEW SERVER STATE. Aurora connects to port 1433 from its own network: let it through the firewall
                or security group.
              </p>
            </details>
            <DatabaseForm initial={EMPTY} editing={false} busy={busy}
              onSubmit={async (payload) => {
                const problem = await onSave(payload);
                if (problem === null) setAdding(false);
                return problem;
              }}
              onCancel={empty ? undefined : () => setAdding(false)} />
          </div>
        ) : (
          <Button variant="outline" onClick={() => { setEditing(null); setAdding(true); }} disabled={busy}>
            Add another database
          </Button>
        )}
      </CardContent>
      <DisconnectConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => { if (!open) setRemoving(null); }}
        connectorName={removing?.displayName ?? "this database"}
        description="Its Access rules are removed with it, and so is any approved query limited to this database alone. Other approved queries stay."
        onConfirm={() => {
          const target = removing;
          setRemoving(null);
          if (target) void onRemove(target);
        }}
      />
    </Card>
  );
}
