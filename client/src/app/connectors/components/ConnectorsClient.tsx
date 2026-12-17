"use client";

import React, { useState, useMemo, useEffect } from "react";
import { useSearchParams } from "next/navigation";
import ConnectorGrid from "@/components/connectors/ConnectorGrid";
import ConnectorHeader from "@/components/connectors/ConnectorHeader";
import { PageShell } from "@/components/page/PageShell";
import { connectorRegistry } from "@/components/connectors/ConnectorRegistry";
import { useQuery, type Fetcher } from "@/lib/query";
import { useToast } from "@/hooks/use-toast";

interface StatusPayload {
  connectors: Record<string, { connected?: boolean; pending?: boolean }>;
}

interface ConnectorStatuses {
  connected: Record<string, boolean>;
  // Set up but not proven yet: a webhook alert source whose first request has not arrived.
  pending: Record<string, boolean>;
}

const statusFetcher: Fetcher<ConnectorStatuses> = async (_key, signal) => {
  const res = await fetch("/api/connectors/status", { credentials: "include", signal });
  if (!res.ok) throw new Error(`connectors/status ${res.status}`);
  const data: StatusPayload = await res.json();
  const connectors = data.connectors || {};
  const result: ConnectorStatuses = { connected: {}, pending: {} };
  for (const [id, info] of Object.entries(connectors)) {
    result.connected[id] = info.connected === true;
    result.pending[id] = info.connected !== true && info.pending === true;
  }
  return result;
};

function syncLocalStorage(connectorId: string, connectorName: string, isConnected: boolean, storageKey?: string): void {
  const key = storageKey || `is${connectorName}Connected`;
  if (isConnected) {
    localStorage.setItem(key, "true");
  } else {
    localStorage.removeItem(key);
  }
}

export default function ConnectorsClient() {
  const searchParams = useSearchParams();
  const highlightConnector = searchParams.get("highlight") || "";
  const [searchQuery, setSearchQuery] = useState(highlightConnector);
  const { toast } = useToast();

  // Landing from the one-click GitHub signup: greet and scrub the param.
  useEffect(() => {
    if (searchParams.get("installed") !== "github") return;
    toast({
      title: "GitHub connected",
      description:
        "Aurora is now reviewing pull requests on the repositories you selected. You can adjust them from the GitHub connector.",
    });
    const url = new URL(globalThis.location.href);
    url.searchParams.delete("installed");
    globalThis.history.replaceState(null, "", url.toString());
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const [selectedCategories, setSelectedCategories] = useState<string[]>([]);

  const allConnectors = useMemo(() => connectorRegistry.getAll(), []);

  const { data: fetchedStatus, isLoading } = useQuery<ConnectorStatuses>(
    "/api/connectors/status",
    statusFetcher,
    {
      staleTime: 10_000,
      retryCount: 3,
      retryDelay: 2000,
      revalidateOnFocus: true,
      revalidateOnEvents: ["providerStateChanged"],
    },
  );

  const connectedStatus = fetchedStatus?.connected;
  const statuses = connectedStatus ?? {};
  const pendingSetup = fetchedStatus?.pending ?? {};

  useEffect(() => {
    if (!connectedStatus) return;
    for (const connector of allConnectors) {
      const connected = connectedStatus[connector.id] ?? false;
      syncLocalStorage(connector.id, connector.name, connected, connector.storageKey);
    }
  }, [connectedStatus, allConnectors]);

  const availableCategories = useMemo(() => {
    const categories = new Set<string>();
    allConnectors.forEach((connector) => {
      if (connector.category) {
        categories.add(connector.category);
      }
    });
    return Array.from(categories).sort((a, b) => a.localeCompare(b));
  }, [allConnectors]);

  const filteredConnectors = useMemo(() => {
    let filtered = allConnectors;

    if (selectedCategories.length > 0) {
      filtered = filtered.filter((connector) =>
        connector.category && selectedCategories.includes(connector.category)
      );
    }

    if (searchQuery.trim()) {
      const query = searchQuery.toLowerCase();
      filtered = filtered.filter(
        (connector) =>
          connector.name.toLowerCase().includes(query) ||
          connector.description.toLowerCase().includes(query) ||
          (connector.category && connector.category.toLowerCase().includes(query))
      );
    }

    return filtered;
  }, [allConnectors, searchQuery, selectedCategories]);

  const { installedConnectors, pendingConnectors, availableConnectors } = useMemo(() => {
    const sorted = [...filteredConnectors].sort((a, b) => a.name.localeCompare(b.name));
    return {
      installedConnectors: sorted.filter((connector) => statuses[connector.id]),
      pendingConnectors: sorted.filter((connector) => !statuses[connector.id] && pendingSetup[connector.id]),
      availableConnectors: sorted.filter((connector) => !statuses[connector.id] && !pendingSetup[connector.id]),
    };
  }, [filteredConnectors, statuses, pendingSetup]);

  const handleCategoryToggle = (category: string) => {
    setSelectedCategories((prev) =>
      prev.includes(category)
        ? prev.filter((c) => c !== category)
        : [...prev, category]
    );
  };

  return (
    <div className="flex-1 overflow-auto overscroll-none">
      <PageShell>
        <ConnectorHeader
          searchQuery={searchQuery}
          onSearchChange={setSearchQuery}
          selectedCategories={selectedCategories}
          onCategoryToggle={handleCategoryToggle}
          onCategoriesClear={() => setSelectedCategories([])}
          availableCategories={availableCategories}
        />
        
        {isLoading ? (
          <div className="flex items-center justify-center py-16">
            <div className="text-muted-foreground">Loading connectors...</div>
          </div>
        ) : (
          <>
            {installedConnectors.length > 0 && (
              <div className="mb-8">
                <div className="border-b border-green-500 pb-4 mb-6">
                  <h2 className="text-xl font-semibold flex items-center gap-2">
                    <span className="w-2 h-2 rounded-full bg-green-500"></span>
                    Installed
                  </h2>
                </div>
                <ConnectorGrid connectors={installedConnectors} connectedStatus={statuses} />
              </div>
            )}
            
            {pendingConnectors.length > 0 && (
              <div className="mb-8">
                <div className="border-b border-amber-500 pb-4 mb-6">
                  <h2 className="text-xl font-semibold flex items-center gap-2">
                    <span className="w-2 h-2 rounded-full bg-amber-500"></span>
                    <span>Finish setup</span>
                  </h2>
                </div>
                <ConnectorGrid connectors={pendingConnectors} connectedStatus={statuses} pendingSetup={pendingSetup} />
              </div>
            )}

            {availableConnectors.length > 0 && (
              <div>
                <h2 className="text-xl font-semibold mb-4">Available</h2>
                <ConnectorGrid connectors={availableConnectors} connectedStatus={statuses} />
              </div>
            )}
            
            {installedConnectors.length === 0 && pendingConnectors.length === 0 && availableConnectors.length === 0 && (
              <div className="flex flex-col items-center justify-center py-16 text-center">
                <p className="text-muted-foreground text-lg mb-2">No connectors found</p>
                <p className="text-muted-foreground text-sm">Try adjusting your search or filters</p>
              </div>
            )}
          </>
        )}
      </PageShell>
    </div>
  );
}
