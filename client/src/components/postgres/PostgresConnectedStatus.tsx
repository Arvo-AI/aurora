"use client";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import type { PostgresStatus } from "@/lib/services/postgres";

interface PostgresConnectedStatusProps {
  status: PostgresStatus;
  onDisconnect: () => Promise<void>;
  loading: boolean;
}

export function PostgresConnectedStatus({
  status,
  onDisconnect,
  loading,
}: PostgresConnectedStatusProps) {
  const hostPort = status.host ? `${status.host}${status.port ? `:${status.port}` : ""}` : "Unknown";
  const items: { label: string; value: string }[] = [
    { label: "Name", value: status.name || "Unknown" },
    { label: "Host", value: hostPort },
    { label: "Database", value: status.database || "Unknown" },
    { label: "User", value: status.user || "Unknown" },
    { label: "SSL mode", value: status.sslmode || "Unknown" },
    { label: "Server version", value: status.serverVersion || "Unknown" },
  ];

  return (
    <Card>
      <CardHeader>
        <CardTitle>PostgreSQL Connected</CardTitle>
        <CardDescription>
          Aurora is connected to your database and opens read-only sessions
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-6">
        <div className="grid md:grid-cols-3 gap-4">
          {items.map((item) => (
            <div key={item.label} className="p-4 border rounded-lg">
              <p className="text-xs text-muted-foreground uppercase tracking-wide">{item.label}</p>
              <p className="text-base font-semibold truncate" title={item.value}>
                {item.value}
              </p>
            </div>
          ))}
        </div>

        {status.canWrite === true && (
          <div
            role="alert"
            className="p-3 bg-amber-50 dark:bg-amber-950/20 border border-amber-200 dark:border-amber-800 rounded"
          >
            <p className="text-sm text-amber-900 dark:text-amber-300">
              This database user can also change data. Aurora only reads, but a read-only user is safer.
            </p>
          </div>
        )}

        <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
          <div className="text-xs text-muted-foreground">
            Connected since{" "}
            <strong>
              {(() => {
                if (!status.validatedAt) return "just now";
                const date = new Date(status.validatedAt);
                return !Number.isNaN(date.getTime())
                  ? date.toLocaleString()
                  : "just now";
              })()}
            </strong>
          </div>
          <Button variant="outline" onClick={onDisconnect} disabled={loading}>
            {loading ? "Disconnecting…" : "Disconnect PostgreSQL"}
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}
