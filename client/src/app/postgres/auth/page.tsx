"use client";

import { useEffect, useState } from "react";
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
  const [isInitialLoad, setIsInitialLoad] = useState(true);

  const updateLocalStorageConnection = (connected: boolean) => {
    if (typeof window === "undefined") return;
    if (connected) {
      localStorage.setItem("isPostgresConnected", "true");
    } else {
      localStorage.removeItem("isPostgresConnected");
    }
    window.dispatchEvent(new CustomEvent("providerStateChanged"));
  };

  const fetchAndUpdateStatus = async () => {
    const result = await postgresService.getStatus();
    setStatus(result);

    if (typeof window !== "undefined" && result) {
      localStorage.setItem(CACHE_KEY, JSON.stringify(result));
    }

    updateLocalStorageConnection(result?.connected ?? false);
  };

  const loadStatus = async (skipCache = false) => {
    try {
      if (!skipCache && typeof window !== "undefined") {
        const cached = localStorage.getItem(CACHE_KEY);
        if (cached) {
          try {
            const parsed = JSON.parse(cached) as PostgresStatus;
            setStatus(parsed);
            updateLocalStorageConnection(parsed?.connected ?? false);
            if (isInitialLoad) {
              setIsInitialLoad(false);
              void fetchAndUpdateStatus();
              return;
            }
            return;
          } catch {
            localStorage.removeItem(CACHE_KEY);
          }
        }
      }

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

      setStatus({ connected: false });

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

        {!isConnected ? (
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
    </div>
    </ConnectorAuthGuard>
  );
}
