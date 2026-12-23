"use client";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import type { QueryLogEvent } from "@/lib/services/sqlserver";

const OUTCOME: Record<string, { label: string; tone: string }> = {
  ok: { label: "Ran", tone: "text-green-700 dark:text-green-400" },
  refused: { label: "Refused", tone: "text-amber-700 dark:text-amber-400" },
  timeout: { label: "Timed out", tone: "text-red-700 dark:text-red-400" },
  error: { label: "Failed", tone: "text-red-700 dark:text-red-400" },
};

function when(iso: string | null): string {
  if (!iso) return "";
  return new Date(iso).toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
}

const DATABASE_CHANGE: Record<string, string> = {
  sql_database_added: "Added",
  sql_database_changed: "Changed",
  sql_database_removed: "Removed",
};

/** Which database, where, and the login Aurora uses for it. */
function databaseChange(event: QueryLogEvent, label: string): { label: string; tone: string; text: string } {
  const where = event.host ? ` at ${event.host}:${event.port ?? 1433}` : "";
  const login = event.login ? `, login ${event.login}` : "";
  return { label, tone: "text-blue-700 dark:text-blue-400", text: `${event.database ?? "a database"}${where}${login}` };
}

function summary(event: QueryLogEvent): { label: string; tone: string; text: string } {
  const change = DATABASE_CHANGE[event.action];
  if (change) return databaseChange(event, change);
  if (event.action === "sql_query_saved") {
    return { label: "Saved", tone: "text-blue-700 dark:text-blue-400", text: event.query ?? "a query" };
  }
  if (event.action === "sql_query_deleted") {
    return { label: "Deleted", tone: "text-muted-foreground", text: event.query ?? "a query" };
  }
  const outcome = OUTCOME[event.outcome ?? ""] ?? { label: event.outcome ?? "", tone: "" };
  const parts = [event.query ?? "?", event.database ? `on ${event.database}` : ""];
  if (event.outcome === "ok") {
    const rows = event.rows ?? 0;
    parts.push(`· ${rows}${event.truncated ? "+" : ""} ${rows === 1 && !event.truncated ? "row" : "rows"}`);
  }
  if (event.durationMs != null) {
    parts.push(event.durationMs < 1000 ? `· ${event.durationMs} ms` : `· ${(event.durationMs / 1000).toFixed(1)} s`);
  }
  return { ...outcome, text: parts.filter(Boolean).join(" ") };
}

export function SQLServerQueryLog({
  events, loading, onRefresh,
}: Readonly<{ events: QueryLogEvent[]; loading: boolean; onRefresh: () => void }>) {
  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-3 space-y-0">
        <div className="space-y-1.5">
          <CardTitle>Query log</CardTitle>
          <CardDescription>
            Every time Aurora was asked to run an approved query, including refused and timed-out runs, and every change to the approved queries and to the databases and logins Aurora uses. Admins only.
          </CardDescription>
        </div>
        <Button variant="outline" size="sm" onClick={onRefresh} disabled={loading}>
          {loading ? "Loading…" : "Refresh"}
        </Button>
      </CardHeader>
      <CardContent>
        {events.length === 0 ? (
          <p className="text-sm text-muted-foreground">Nothing yet.</p>
        ) : (
          <ul className="divide-y border rounded-lg">
            {events.map((event) => {
              const line = summary(event);
              // A run records values by name; a saved or deleted query lists the names it takes.
              const params = Array.isArray(event.params)
                ? event.params.map((name) => `@${name}`)
                : Object.entries(event.params ?? {}).map(([k, v]) => `@${k} = ${String(v)}`);
              return (
                <li key={event.id}>
                  <details className="p-3">
                    <summary className="cursor-pointer list-none grid grid-cols-[9rem_5.5rem_minmax(0,1fr)] gap-3 text-sm items-baseline">
                      <span className="text-xs tabular-nums text-muted-foreground">{when(event.at)}</span>
                      <span className={`text-xs font-medium ${line.tone}`}>{line.label}</span>
                      <span className="min-w-0 truncate">
                        <span className="font-mono">{line.text}</span>
                        <span className="text-muted-foreground"> · {event.who}</span>
                      </span>
                    </summary>
                    <div className="mt-2 space-y-2 text-xs">
                      {event.error && <p className="text-red-700 dark:text-red-400">{event.error}</p>}
                      {params.length > 0 && (
                        <p className="text-muted-foreground">
                          Parameters: {params.join(", ")}
                        </p>
                      )}
                      {event.sql && (
                        <pre className="rounded bg-muted/60 border p-2 overflow-auto leading-snug font-mono">{event.sql}</pre>
                      )}
                    </div>
                  </details>
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
