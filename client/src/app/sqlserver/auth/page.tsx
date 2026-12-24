"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useToast } from "@/hooks/use-toast";
import { useUser } from "@/hooks/useAuthHooks";
import { isAdmin as checkAdmin } from "@/lib/roles";
import { apiErrorMessage } from "@/lib/services/api-client";
import {
  sqlserverService,
  type ApprovedQuery,
  type QueryLogEvent,
  type SQLServerConnectPayload,
  type SQLServerDatabase,
  type SQLServerStatus,
} from "@/lib/services/sqlserver";
import ConnectorAuthGuard from "@/components/connectors/ConnectorAuthGuard";
import { SQLServerDatabases } from "@/components/sqlserver/SQLServerDatabases";
import { SQLServerQueries } from "@/components/sqlserver/SQLServerQueries";
import { SQLServerQueryLog } from "@/components/sqlserver/SQLServerQueryLog";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";

function announce(connected: boolean) {
  if (typeof window === "undefined") return;
  if (connected) localStorage.setItem("isSQLServerConnected", "true");
  else localStorage.removeItem("isSQLServerConnected");
  window.dispatchEvent(new CustomEvent("providerStateChanged"));
  window.dispatchEvent(new Event("sqlserverStateChanged"));
}

export default function SQLServerAuthPage() {
  const { toast } = useToast();
  const { user } = useUser();
  const admin = checkAdmin(user?.role);
  const [status, setStatus] = useState<SQLServerStatus>({ connected: false, databases: [] });
  const [queries, setQueries] = useState<ApprovedQuery[]>([]);
  // The editor waits for the first full list: a save merged into an empty one would hide the rest.
  const [queriesLoaded, setQueriesLoaded] = useState(false);
  const [queriesFailed, setQueriesFailed] = useState(false);
  const [log, setLog] = useState<QueryLogEvent[]>([]);
  const [logLoading, setLogLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState<ApprovedQuery | null>(null);

  // Bumped by every change to the list, so a load that started earlier cannot undo it.
  const queriesVersion = useRef(0);

  const granted = status.databases.some((db) => db.allowed);

  // On failure the last list stays: an empty one would claim there are none.
  const loadQueries = useCallback(async () => {
    const version = ++queriesVersion.current;
    setQueriesFailed(false);
    try {
      const next = await sqlserverService.listQueries();
      if (version === queriesVersion.current) {
        setQueries(next);
        setQueriesLoaded(true);
      }
    } catch (error) {
      setQueriesFailed(true);
      toast({ title: "Could not load the approved queries", description: apiErrorMessage(error, "Try again."), variant: "destructive" });
    }
  }, [toast]);

  const loadLog = useCallback(async () => {
    setLogLoading(true);
    try {
      setLog(await sqlserverService.queryLog());
    } catch (error) {
      toast({ title: "Could not load the query log", description: apiErrorMessage(error, "Use Refresh to try again."), variant: "destructive" });
    } finally {
      setLogLoading(false);
    }
  }, [toast]);

  useEffect(() => {
    void (async () => {
      let next: SQLServerStatus | null = null;
      try {
        next = await sqlserverService.getStatus();
        setStatus(next);
        announce(next.connected);
      } catch (error) {
        toast({ title: "Unable to load SQL Server", description: apiErrorMessage(error, "Try again."), variant: "destructive" });
      } finally {
        setLoaded(true);
      }
      // Someone outside the granted teams would only be refused.
      if (next?.databases.some((db) => db.allowed)) await loadQueries();
    })();
  }, [toast, loadQueries]);

  useEffect(() => {
    if (admin) void loadLog();
  }, [admin, loadLog]);

  /** Resolves to SQL Server's reason when it refused, or null once saved. */
  const saveDatabase = async (payload: SQLServerConnectPayload): Promise<string | null> => {
    setBusy(true);
    try {
      const result = await sqlserverService.connect(payload);
      setStatus({ connected: result.connected, databases: result.databases ?? [] });
      announce(true);
      toast({
        title: result.replaced ? "Database updated" : "Database added",
        description: `${payload.database} on ${payload.host} accepted the login.`,
      });
      if (result.databases?.some((db) => db.allowed)) await loadQueries();
      if (admin) void loadLog();
      return null;
    } catch (error) {
      // Shown in the form, where it stays: the fix is often a field in that form.
      return apiErrorMessage(error, "SQL Server did not accept these details.");
    } finally {
      setBusy(false);
    }
  };

  const removeDatabase = async (db: SQLServerDatabase) => {
    setBusy(true);
    try {
      const result = await sqlserverService.remove(db.accountId, db.validatedAt);
      setStatus({ connected: result.connected, databases: result.databases ?? [] });
      announce(result.connected);
      toast({ title: "Database removed" });
      // A removal can take queries with it, and the log records both.
      if (result.databases?.some((d) => d.allowed)) await loadQueries();
      if (admin) void loadLog();
    } catch (error) {
      toast({ title: "Could not remove it", description: apiErrorMessage(error, "Try again."), variant: "destructive" });
      // It may have changed since the page loaded: show what is there now.
      try {
        const next = await sqlserverService.getStatus();
        setStatus(next);
      } catch {
        // The toast above already says it failed.
      }
    } finally {
      setBusy(false);
    }
  };

  const saveQuery = async (query: Omit<ApprovedQuery, "id" | "otherDatabases"> & { id?: number }): Promise<string | null> => {
    try {
      const saved = await sqlserverService.saveQuery(query);
      queriesVersion.current++;
      setQueries((prev) =>
        [...prev.filter((q) => q.id !== saved.id), saved].sort((a, b) => a.name.localeCompare(b.name)),
      );
      toast({ title: query.id ? "Query updated" : "Query approved", description: saved.name });
      if (admin) void loadLog();
      return null;
    } catch (error) {
      return apiErrorMessage(error, "The query could not be saved.");
    }
  };

  const confirmDelete = async () => {
    const query = deleting;
    setDeleting(null);
    if (!query) return;
    try {
      await sqlserverService.deleteQuery(query.id);
      queriesVersion.current++;
      setQueries((prev) => prev.filter((q) => q.id !== query.id));
      toast({ title: "Query removed", description: query.name });
      if (admin) void loadLog();
    } catch (error) {
      toast({ title: "Could not remove it", description: apiErrorMessage(error, "Try again."), variant: "destructive" });
    }
  };

  return (
    <ConnectorAuthGuard connectorName="SQL Server">
      <div className="container mx-auto py-8 px-4 max-w-5xl space-y-6">
        <div>
          <h1 className="text-3xl font-bold">SQL Server</h1>
          <p className="text-muted-foreground mt-1">
            People ask in chat or Slack and Aurora runs one of the queries you approved, within the time and row limits
            you set. Nothing else runs, and every run is logged. Aurora connects only with a login that has no right
            beyond reading in the database it connects to, checked before every run, and rolls each run back as
            well. Give that login no write rights in your other databases either.
          </p>
        </div>

        {!loaded && <p className="text-sm text-muted-foreground">Loading…</p>}

        {loaded && (
          <SQLServerDatabases databases={status.databases} admin={admin} busy={busy} onSave={saveDatabase} onRemove={removeDatabase} />
        )}

        {status.connected && (
          <div className="rounded-lg border p-4 text-sm">
            <p className="font-medium">Who can run these queries</p>
            <p className="text-muted-foreground mt-1">
              Everyone in your organization, unless an admin has limited SQL Server to a team in{" "}
              <Link href="/settings?tab=organization" className="text-blue-600 hover:underline">
                Settings, Organization, Access
              </Link>
              . With more than one database, each can go to a different team.
            </p>
          </div>
        )}

        {status.connected && granted && !queriesLoaded && (
          <p className="text-sm text-muted-foreground">
            {queriesFailed ? "Could not load the approved queries. " : "Loading the approved queries…"}
            {queriesFailed && (
              <button type="button" className="text-blue-600 hover:underline" onClick={() => void loadQueries()}>
                Try again
              </button>
            )}
          </p>
        )}
        {status.connected && granted && queriesLoaded && (
          <SQLServerQueries queries={queries} canEdit={admin} onSave={saveQuery}
            databases={status.databases.filter((db) => db.allowed)}
            onDelete={async (query) => setDeleting(query)} />
        )}
        {status.connected && !granted && (
          <p className="text-sm text-muted-foreground">
            Your team was not granted any of these databases, so you cannot see or run their queries. An admin
            can grant them in{" "}
            <Link href="/settings?tab=organization" className="text-blue-600 hover:underline">
              Settings, Organization, Access
            </Link>
            .
          </p>
        )}

        {/* Past runs stay readable after the last database is removed. */}
        {admin && loaded && (
          <SQLServerQueryLog events={log} loading={logLoading} onRefresh={() => void loadLog()} />
        )}
      </div>

      <AlertDialog open={deleting !== null} onOpenChange={(open) => { if (!open) setDeleting(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Remove {deleting?.name}?</AlertDialogTitle>
            <AlertDialogDescription>
              Nobody will be able to run it. Its past runs stay in the log.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={() => void confirmDelete()}>Remove</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </ConnectorAuthGuard>
  );
}
