"use client";

import { useCallback, useEffect, useState } from "react";
import { Check, Copy, Loader2, Trash2 } from "lucide-react";
import { useCanWriteConnectors } from "@/components/connectors/ConnectorAuthGuard";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { DisconnectConfirmDialog } from "@/components/ui/disconnect-confirm-dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/hooks/use-toast";
import { getUserFriendlyError } from "@/lib/utils";
import { Laptop, NewLaptop, laptopService } from "@/lib/services/laptops";

/** The CLI's package, as cli/README.md installs it. */
const INSTALL = "npm install -g aurora-sre";

function lastSeen(laptop: Laptop): string {
  if (laptop.online) return "Online";
  if (!laptop.lastSeenAt) return "Not connected yet";
  return `Last seen ${new Date(laptop.lastSeenAt).toLocaleString()}`;
}

function CopyLine({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // No clipboard access: the line is selectable.
    }
  };
  return (
    <div className="flex items-start gap-2 rounded-md border bg-muted/40 p-3">
      <code className="min-w-0 flex-1 break-all font-mono text-xs">{text}</code>
      <Button variant="ghost" size="sm" onClick={copy} aria-label="Copy">
        {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
      </Button>
    </div>
  );
}

export default function LaptopsPage() {
  const { toast } = useToast();
  const { canWrite, isLoaded } = useCanWriteConnectors();
  const [laptops, setLaptops] = useState<Laptop[]>([]);
  const [enabled, setEnabled] = useState(true);
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState("");
  const [adding, setAdding] = useState(false);
  const [added, setAdded] = useState<NewLaptop | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [removing, setRemoving] = useState<Laptop | null>(null);

  const load = useCallback(async () => {
    try {
      const data = await laptopService.list();
      setLaptops(data.laptops);
      setEnabled(data.enabled);
    } catch (error: unknown) {
      toast({
        title: "Could not load the laptops",
        description: getUserFriendlyError(error),
        variant: "destructive",
      });
    } finally {
      setLoading(false);
    }
  }, [toast]);

  useEffect(() => {
    load();
  }, [load]);

  const add = async () => {
    setAdding(true);
    try {
      setAdded(await laptopService.add(name.trim()));
      setName("");
      await load();
    } catch (error: unknown) {
      toast({
        title: "Could not add a laptop",
        description: getUserFriendlyError(error),
        variant: "destructive",
      });
    } finally {
      setAdding(false);
    }
  };

  const share = async (laptop: Laptop, shared: boolean) => {
    setBusy(laptop.id);
    try {
      await laptopService.setShared(laptop.id, shared);
      await load();
    } catch (error: unknown) {
      toast({
        title: `Could not change who can use ${laptop.name}`,
        description: getUserFriendlyError(error),
        variant: "destructive",
      });
    } finally {
      setBusy(null);
    }
  };

  const disconnect = async (laptop: Laptop) => {
    setRemoving(null);
    setBusy(laptop.id);
    try {
      await laptopService.disconnect(laptop.id);
      if (added?.id === laptop.id) setAdded(null);
      await load();
    } catch (error: unknown) {
      toast({
        title: `Could not disconnect ${laptop.name}`,
        description: getUserFriendlyError(error),
        variant: "destructive",
      });
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="container mx-auto py-8 px-4 max-w-4xl space-y-6">
      <div>
        <h1 className="text-3xl font-bold">Laptops</h1>
        <p className="text-muted-foreground mt-1">
          A connected laptop lets Aurora run read-only commands with the logins already on it.
          It runs them for its owner only, unless the owner shares it with the organization.
        </p>
      </div>

      {!enabled && !loading && (
        <p className="rounded-md border border-dashed p-3 text-sm text-muted-foreground">
          The laptop runner is turned off on this install.
        </p>
      )}

      {isLoaded && canWrite && enabled && (
        <Card>
          <CardHeader>
            <CardTitle>Add a laptop</CardTitle>
            <CardDescription>
              The laptop will be yours: add it from your own account, on your own machine.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="flex flex-wrap items-end gap-3">
              <div className="min-w-[220px] flex-1 space-y-2">
                <Label htmlFor="laptop-name">Name (optional)</Label>
                <Input
                  id="laptop-name"
                  placeholder="work laptop"
                  maxLength={255}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
              </div>
              <Button onClick={add} disabled={adding}>
                {adding && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                Create a token
              </Button>
            </div>
            {added && (
              <div className="space-y-2">
                <p className="text-sm">
                  Run this on the laptop, or paste it into your coding agent. The token is shown
                  once.
                </p>
                <CopyLine text={`${INSTALL} && ${added.command}`} />
              </div>
            )}
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Connected laptops</CardTitle>
          <CardDescription>
            Whose laptops Aurora can reach production through, and with which logins.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {loading ? (
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" />
              Loading&hellip;
            </div>
          ) : laptops.length === 0 ? (
            <p className="text-sm text-muted-foreground">No laptop is connected.</p>
          ) : (
            <ul className="space-y-4">
              {laptops.map((laptop) => (
                <li key={laptop.id} className="rounded-md border p-4">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-medium">{laptop.name}</span>
                        <Badge variant={laptop.online ? "default" : "outline"} className="text-xs font-normal">
                          {laptop.online ? "Online" : "Offline"}
                        </Badge>
                        <Badge variant="outline" className="text-xs font-normal">
                          {laptop.shared ? "Shared with the organization" : "Owner only"}
                        </Badge>
                      </div>
                      <p className="mt-1 text-xs text-muted-foreground">
                        {laptop.mine ? "Yours" : laptop.owner || "Unknown owner"}
                        {" · "}
                        {lastSeen(laptop)}
                        {laptop.platform ? ` · ${laptop.platform}` : ""}
                        {laptop.cliVersion ? ` · CLI ${laptop.cliVersion}` : ""}
                      </p>
                    </div>
                    {isLoaded && canWrite && (
                      <div className="flex items-center gap-4">
                        {laptop.mine && (
                          <div className="flex items-center gap-2">
                            <Switch
                              id={`share-${laptop.id}`}
                              checked={laptop.shared}
                              disabled={busy === laptop.id}
                              onCheckedChange={(checked) => share(laptop, checked)}
                            />
                            <Label htmlFor={`share-${laptop.id}`} className="text-xs font-normal">
                              Share with the organization
                            </Label>
                          </div>
                        )}
                        <Button
                          variant="ghost"
                          size="sm"
                          disabled={busy === laptop.id}
                          onClick={() => setRemoving(laptop)}
                          aria-label={`Disconnect ${laptop.name}`}
                        >
                          {busy === laptop.id ? (
                            <Loader2 className="h-4 w-4 animate-spin" />
                          ) : (
                            <Trash2 className="h-4 w-4" />
                          )}
                        </Button>
                      </div>
                    )}
                  </div>
                  {laptop.programs.length === 0 ? (
                    <p className="mt-3 text-xs text-muted-foreground">
                      Nothing Aurora can run on it yet.
                    </p>
                  ) : (
                    <ul className="mt-3 space-y-1">
                      {laptop.programs.map((program) => (
                        <li key={program.program} className="flex flex-wrap items-center gap-2 text-xs">
                          <Badge variant="secondary" className="font-mono font-normal">
                            {program.program}
                          </Badge>
                          <span className="text-muted-foreground">
                            {program.inScope.length ? program.inScope.join(", ") : "nothing in scope"}
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                  {laptop.foundNotRun.length > 0 && (
                    <p className="mt-2 text-xs text-muted-foreground">
                      Found, not used: {laptop.foundNotRun.join(", ")}
                    </p>
                  )}
                </li>
              ))}
            </ul>
          )}
        </CardContent>
      </Card>

      <DisconnectConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => {
          if (!open) setRemoving(null);
        }}
        connectorName={removing?.name || "laptop"}
        description="Aurora stops running commands on this laptop and its token stops working. The CLI stays installed on the machine until its owner runs aurora uninstall."
        onConfirm={() => {
          if (removing) void disconnect(removing);
        }}
      />
    </div>
  );
}
