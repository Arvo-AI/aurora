"use client";

import { useEffect, useRef, useState } from "react";
import { useToast } from "@/hooks/use-toast";
import { postgresService, PostgresStatus, PostgresSslMode } from "@/lib/services/postgres";
import { PostgresConnectionStep } from "@/components/postgres/PostgresConnectionStep";
import { PostgresConnectedStatus } from "@/components/postgres/PostgresConnectedStatus";
import { getUserFriendlyError } from "@/lib/utils";
import ConnectorAuthGuard from "@/components/connectors/ConnectorAuthGuard";

const CACHE_KEY = "postgres_connection_status";

export default function PostgresAuthPage() {
  const { toast } = useToast();
  const [name, setName] = useState("");
  const [host, setHost] = useState("");
  const [port, setPort] = useState("5432");
  const [database, setDatabase] = useState("");
  const [user, setUser] = useState("");
  const [password, setPassword] = useState("");
  const [sslmode, setSslmode] = useState<PostgresSslMode>("require");
  const [status, setStatus] = useState<PostgresStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [statusLoaded, setStatusLoaded] = useState(false);
  const [refreshFailed, setRefreshFailed] = useState(false);

  const updateLocalStorageConnection = (connected: boolean) => {
    if (typeof window === "undefined") return;
    if (connected) {
      localStorage.setItem("isPostgresConnected", "true");
    } else {
      localStorage.removeItem("isPostgresConnected");
    }
    window.dispatchEvent(new CustomEvent("providerStateChanged"));
  };

  // Each connect, disconnect or status request takes a number. A status answer that
  // started before the latest connect or disconnect is out of date and is ignored.
  const requestId = useRef(0);

  const fetchAndUpdateStatus = async () => {
    const mine = ++requestId.current;
    const result = await postgresService.getStatus();
    if (mine !== requestId.current) return;
    setStatusLoaded(true);

    if (!result) {
      // Could not ask: keep what was last confirmed on screen.
      setRefreshFailed(true);
      return;
    }
    setRefreshFailed(false);
    setStatus(result);
    updateLocalStorageConnection(result.connected);
  };

  // The status is always asked live. A saved copy in this browser could show a
  // connection that was signed out of or removed, so none is kept or read.
  const loadStatus = async () => {
    try {
      if (typeof window !== "undefined") localStorage.removeItem(CACHE_KEY);
      await fetchAndUpdateStatus();
    } catch (error: unknown) {
      console.error("[postgres] Failed to load status", error);
      toast({
        title: "Error",
        description: "Unable to load PostgreSQL status",
        variant: "destructive",
      });
    }
  };

  useEffect(() => {
    void loadStatus();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handleConnect = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    requestId.current += 1;
    setLoading(true);

    try {
      const result = await postgresService.connect({
        name,
        host,
        port: Number(port),
        database,
        user,
        password,
        sslmode,
      });

      if (!result.success) {
        updateLocalStorageConnection(false);
        toast({
          title: "Failed to connect to PostgreSQL",
          description: result.error || "Could not connect to the database. Please check the details and try again.",
          variant: "destructive",
        });
        return;
      }

      const newStatus: PostgresStatus = {
        connected: true,
        name: result.name,
        host: result.host,
        port: result.port,
        database: result.database,
        user: result.user,
        sslmode: result.sslmode,
        serverVersion: result.serverVersion,
        canWrite: result.canWrite,
      };
      setStatus(newStatus);
      setStatusLoaded(true);
      setRefreshFailed(false);
      updateLocalStorageConnection(true);

      toast({
        title: "Success",
        description: "PostgreSQL connected successfully.",
      });

      await fetchAndUpdateStatus();

      try {
        await fetch("/api/provider-preferences", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "add", provider: "postgres" }),
        });
        window.dispatchEvent(
          new CustomEvent("providerPreferenceChanged", {
            detail: { providers: ["postgres"] },
          })
        );
      } catch (prefErr: unknown) {
        console.warn("[postgres] Failed to update provider preferences", prefErr);
      }
    } catch (error: unknown) {
      console.error("[postgres] Connect failed", error);
      const message = getUserFriendlyError(error);
      toast({
        title: "Failed to connect to PostgreSQL",
        description: message,
        variant: "destructive",
      });
    } finally {
      setLoading(false);
      setPassword("");
    }
  };

  const handleDisconnect = async () => {
    requestId.current += 1;
    setLoading(true);

    try {
      const response = await fetch("/api/connected-accounts/postgres", {
        method: "DELETE",
        credentials: "include",
      });

      if (!response.ok && response.status !== 204) {
        const text = await response.text();
        throw new Error(text || "Failed to disconnect PostgreSQL");
      }

      requestId.current += 1;
      setStatus({ connected: false });
      setRefreshFailed(false);
      setStatusLoaded(true);

      if (typeof window !== "undefined") {
        localStorage.removeItem(CACHE_KEY);
      }

      updateLocalStorageConnection(false);

      toast({
        title: "Success",
        description: "PostgreSQL disconnected successfully.",
      });

      try {
        await fetch("/api/provider-preferences", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "remove", provider: "postgres" }),
        });
        window.dispatchEvent(
          new CustomEvent("providerPreferenceChanged", {
            detail: { providers: [] },
          })
        );
      } catch (prefErr: unknown) {
        console.warn("[postgres] Failed to update provider preferences", prefErr);
      }
    } catch (error: unknown) {
      console.error("[postgres] Disconnect failed", error);
      const message = getUserFriendlyError(error);
      toast({
        title: "Failed to disconnect PostgreSQL",
        description: message,
        variant: "destructive",
      });
    } finally {
      setLoading(false);
    }
  };

  const isConnected = Boolean(status?.connected);

  return (
    <ConnectorAuthGuard connectorName="PostgreSQL">
      <div className="container mx-auto py-8 px-4 max-w-5xl">
        <div className="mb-6">
          <h1 className="text-3xl font-bold">PostgreSQL Integration</h1>
          <p className="text-muted-foreground mt-1">
            Connect a PostgreSQL database so Aurora can read it, read-only, to answer questions and run monitors.
          </p>
        </div>

        {!statusLoaded ? (
          <p className="text-sm text-muted-foreground">Loading...</p>
        ) : !isConnected ? (
          <PostgresConnectionStep
          name={name}
          setName={setName}
          host={host}
          setHost={setHost}
          port={port}
          setPort={setPort}
          database={database}
          setDatabase={setDatabase}
          user={user}
          setUser={setUser}
          password={password}
          setPassword={setPassword}
          sslmode={sslmode}
          setSslmode={setSslmode}
          loading={loading}
          onConnect={handleConnect}
        />
      ) : status ? (
        <PostgresConnectedStatus
          status={status}
          onDisconnect={handleDisconnect}
          loading={loading}
        />
      ) : null}
      {refreshFailed && (
        <p className="mt-4 text-sm text-muted-foreground">Could not refresh the status just now.</p>
      )}
    </div>
    </ConnectorAuthGuard>
  );
}
