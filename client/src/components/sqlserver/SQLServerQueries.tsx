"use client";

import { useState } from "react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import type { ApprovedQuery } from "@/lib/services/sqlserver";

type Draft = { id?: number; name: string; description: string; params: string; sql: string };

const BLANK: Draft = { name: "", description: "", params: "", sql: "" };

function toDraft(query: ApprovedQuery): Draft {
  return { id: query.id, name: query.name, description: query.description, params: query.params.join(", "), sql: query.sql };
}

function QueryEditor({
  initial, busy, error, onSave, onCancel,
}: Readonly<{
  initial: Draft;
  busy: boolean;
  error: string | null;
  onSave: (draft: Draft) => void;
  onCancel: () => void;
}>) {
  const [draft, setDraft] = useState<Draft>(initial);
  const set = (key: keyof Draft) => (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
    setDraft((prev) => ({ ...prev, [key]: event.target.value }));
  return (
    <form
      className="border rounded-lg p-4 space-y-4"
      onSubmit={(event) => { event.preventDefault(); onSave(draft); }}
    >
      <div className="grid md:grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor="q-name">Name</Label>
          <Input id="q-name" placeholder="blocking-sessions" maxLength={80} value={draft.name}
            onChange={set("name")} required autoComplete="off" />
        </div>
        <div className="space-y-2">
          <Label htmlFor="q-params">Parameters (optional)</Label>
          <Input id="q-params" placeholder="session_id, min_wait_ms" value={draft.params} onChange={set("params")}
            autoComplete="off" />
        </div>
      </div>
      <div className="space-y-2">
        <Label htmlFor="q-description">What it answers</Label>
        <Input id="q-description" maxLength={500} placeholder="Sessions blocked right now, and the session blocking each"
          value={draft.description} onChange={set("description")} autoComplete="off" />
        <p className="text-xs text-muted-foreground">Aurora picks a query by this, so say what question it answers.</p>
      </div>
      <div className="space-y-2">
        <Label htmlFor="q-sql">SQL</Label>
        <Textarea id="q-sql" rows={8} className="font-mono text-xs" spellCheck={false}
          placeholder={"SELECT session_id, blocking_session_id, wait_type, wait_time\nFROM sys.dm_exec_requests\nWHERE blocking_session_id <> 0"}
          value={draft.sql} onChange={set("sql")} required />
        <p className="text-xs text-muted-foreground">
          Write each parameter as @name and list it above. Values arrive as text, never as SQL. The query is compiled
          on your databases before it is saved, without running it.
        </p>
      </div>
      {error && (
        <p role="alert" className="text-sm rounded border border-red-300 dark:border-red-800 bg-red-50 dark:bg-red-950/20 p-2 text-red-800 dark:text-red-300 whitespace-pre-wrap">
          {error}
        </p>
      )}
      <div className="flex gap-2">
        <Button type="submit" disabled={busy}>{busy ? "Checking…" : "Save query"}</Button>
        <Button type="button" variant="ghost" onClick={onCancel} disabled={busy}>Cancel</Button>
      </div>
    </form>
  );
}

export function SQLServerQueries({
  queries, canEdit, onSave, onDelete,
}: Readonly<{
  queries: ApprovedQuery[];
  /** Approving a query is an admin's decision; others see the list. */
  canEdit: boolean;
  /** Resolves to an error message, or null once saved. */
  onSave: (query: Omit<ApprovedQuery, "id"> & { id?: number }) => Promise<string | null>;
  onDelete: (query: ApprovedQuery) => Promise<void>;
}>) {
  const [editing, setEditing] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async (draft: Draft) => {
    setBusy(true);
    setError(null);
    const params = draft.params.split(",").map((p) => p.trim().replace(/^@/, "")).filter(Boolean);
    const problem = await onSave({
      id: draft.id, name: draft.name.trim(), description: draft.description.trim(), sql: draft.sql, params,
    });
    setBusy(false);
    if (problem) setError(problem);
    else setEditing(null);
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>Approved queries</CardTitle>
        <CardDescription>
          The only SQL Aurora runs. People ask in chat or Slack, Aurora picks one of these and fills in its
          parameters, and anything else is refused.{canEdit ? "" : " Only an admin can add or change them."}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {queries.length === 0 && !editing && (
          <p className="text-sm text-muted-foreground">No approved queries yet.</p>
        )}
        {queries.map((query) =>
          editing?.id === query.id ? (
            <QueryEditor key={query.id} initial={editing} busy={busy} error={error} onSave={save}
              onCancel={() => { setEditing(null); setError(null); }} />
          ) : (
            <details key={query.id} className="border rounded-lg p-3 group">
              <summary className="cursor-pointer list-none flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <p className="font-medium font-mono text-sm">{query.name}</p>
                  <p className="text-sm text-muted-foreground">{query.description || "No description"}</p>
                  {query.params.length > 0 && (
                    <p className="text-xs text-muted-foreground mt-1">
                      Takes {query.params.map((p) => `@${p}`).join(", ")}
                    </p>
                  )}
                  {/* The SQL is what is being allowed, so it shows without opening the row. */}
                  <p className="text-xs font-mono text-muted-foreground mt-1 truncate group-open:hidden">
                    {query.sql.split("\n").find((line) => line.trim()) ?? ""}
                  </p>
                </div>
                {canEdit && <div className="flex gap-2 shrink-0">
                  <Button variant="outline" size="sm" disabled={busy || editing !== null}
                    onClick={(event) => { event.preventDefault(); setError(null); setEditing(toDraft(query)); }}>
                    Edit
                  </Button>
                  <Button variant="outline" size="sm" disabled={busy || editing !== null}
                    onClick={(event) => { event.preventDefault(); void onDelete(query); }}>
                    Delete
                  </Button>
                </div>}
              </summary>
              <pre className="mt-3 rounded bg-muted/60 border p-2 overflow-auto text-[11px] leading-snug font-mono">{query.sql}</pre>
            </details>
          ),
        )}
        {editing && editing.id === undefined && (
          <QueryEditor initial={editing} busy={busy} error={error} onSave={save}
            onCancel={() => { setEditing(null); setError(null); }} />
        )}
        {canEdit && !editing && (
          <Button variant="outline" onClick={() => { setError(null); setEditing(BLANK); }}>Add a query</Button>
        )}
      </CardContent>
    </Card>
  );
}
