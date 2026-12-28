"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useToast } from "@/hooks/use-toast";
import { useUser } from "@/hooks/useAuthHooks";
import { isAdmin as checkAdmin } from "@/lib/roles";
import { apiErrorMessage } from "@/lib/services/api-client";
import { redisService, type RedisConnectPayload, type RedisInstance, type RedisStatus } from "@/lib/services/redis";
import ConnectorAuthGuard from "@/components/connectors/ConnectorAuthGuard";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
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
import { RedisInstances } from "@/components/redis/RedisInstances";
import { RedisInstanceForm } from "@/components/redis/RedisInstanceForm";

function announce(connected: boolean) {
  if (typeof window === "undefined") return;
  if (connected) localStorage.setItem("isRedisConnected", "true");
  else localStorage.removeItem("isRedisConnected");
  window.dispatchEvent(new CustomEvent("providerStateChanged"));
  window.dispatchEvent(new Event("redisStateChanged"));
}

/** A save or a removal answers from what is stored, which does not say who is answering:
 *  the other instances keep what the last check found. */
function afterChange(prev: RedisStatus, result: RedisStatus & { accountId?: string }): RedisStatus {
  const before = new Map(prev.instances.map((instance) => [instance.accountId, instance]));
  const instances = (result.instances ?? []).map((instance) => {
    const last = before.get(instance.accountId);
    return instance.accountId === result.accountId || !last ? instance : { ...instance, valid: last.valid, error: last.error };
  });
  return { connected: result.connected, instances, aclRules: prev.aclRules };
}

export default function RedisAuthPage() {
  const { toast } = useToast();
  // The last result shown, so a new one replaces it instead of stacking on it.
  const notice = useRef<{ dismiss: () => void } | null>(null);
  const { user } = useUser();
  const admin = checkAdmin(user?.role);
  const [status, setStatus] = useState<RedisStatus>({ connected: false, instances: [] });
  const [loaded, setLoaded] = useState(false);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState<RedisInstance | null>(null);
  const [editing, setEditing] = useState<RedisInstance | null>(null);
  const [problems, setProblems] = useState<Record<string, string>>({});

  const load = useCallback(async () => {
    setFailed(false);
    setBusy(true);
    try {
      const next = await redisService.getStatus();
      setStatus(next);
      announce(next.connected);
    } catch (error) {
      setFailed(true);
      toast({ title: "Unable to load Redis", description: apiErrorMessage(error, "Try again."), variant: "destructive" });
    } finally {
      setLoaded(true);
      setBusy(false);
    }
  }, [toast]);

  useEffect(() => {
    void load();
  }, [load]);

  /** Resolves to the reason it was refused, or null once saved. */
  const save = async (payload: RedisConnectPayload): Promise<string | null> => {
    setBusy(true);
    try {
      const result = await redisService.connect(payload);
      setStatus((prev) => afterChange(prev, result));
      announce(true);
      setAdding(false);
      setEditing(null);
      setProblems({});
      const saved = result.instances?.find((instance) => instance.accountId === result.accountId);
      notice.current?.dismiss();
      notice.current = toast({
        title: result.replaced ? "Login saved" : "Instance added",
        description: `Connected to ${saved?.displayName ?? payload.host}.`,
      });
      return null;
    } catch (error) {
      // Shown in the form, where it stays: the fix is usually a field in that form.
      return apiErrorMessage(error, "Aurora could not connect with these details.");
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    const instance = removing;
    setRemoving(null);
    if (!instance) return;
    setBusy(true);
    setProblems({});
    try {
      const result = await redisService.remove(instance.accountId);
      setStatus((prev) => afterChange(prev, result));
      announce(result.connected);
      // The form may be open on the instance that is now gone.
      setEditing((open) => (open?.accountId === instance.accountId ? null : open));
      notice.current?.dismiss();
      notice.current = toast({ title: "Instance removed", description: instance.displayName });
    } catch (error) {
      // On the row, where it stays: the reason names what has to change first.
      setProblems({ [instance.accountId]: `Could not remove it. ${apiErrorMessage(error, "Try again.")}` });
      setBusy(false);
      void load();
      return;
    }
    setBusy(false);
  };

  const empty = status.instances.length === 0;
  const showForm = loaded && !failed && (empty || adding || editing !== null);

  return (
    <ConnectorAuthGuard connectorName="Redis">
      <div className="container mx-auto py-8 px-4 max-w-5xl space-y-6">
        <div>
          <h1 className="text-3xl font-bold">Redis</h1>
          <p className="text-muted-foreground mt-1">
            Let investigations look inside a Redis instance on AWS (ElastiCache, MemoryDB), Azure (Azure Cache for
            Redis, Azure Managed Redis) or anywhere else: memory and evictions, slow commands, connected clients,
            replication, and the size of keys. Aurora only reads: it sees key names, types and sizes, never the value stored under a key.
          </p>
        </div>

        {!loaded && <p className="text-sm text-muted-foreground">Loading…</p>}
        {loaded && failed && (
          <p className="text-sm text-muted-foreground">
            Could not load your Redis instances.{" "}
            <button type="button" className="text-blue-600 hover:underline" onClick={() => void load()}>Try again</button>
          </p>
        )}

        {loaded && !failed && (
          <Card>
            <CardHeader>
              <CardTitle>{empty ? "Add a Redis instance" : "Instances"}</CardTitle>
              <CardDescription>
                {empty
                  ? "Aurora checks the login before saving it. Passwords and secrets are stored in Vault."
                  : "Each instance has its own login."}
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <RedisInstances instances={status.instances} admin={admin} busy={busy} problems={problems}
                onRemove={setRemoving} onCheck={() => void load()}
                onEdit={(instance) => { setAdding(false); setEditing(instance); }} />
              {showForm ? (
                <div className={empty ? "" : "border rounded-lg p-4"}>
                  {/* Keyed, so the fields start again when another instance is picked. */}
                  <RedisInstanceForm key={editing?.accountId ?? "new"} aclRules={status.aclRules ?? ""} busy={busy}
                    instance={editing ?? undefined} helpOpen={empty} onSubmit={save}
                    onCancel={empty ? undefined : () => { setAdding(false); setEditing(null); }} />
                </div>
              ) : (
                <Button variant="outline" onClick={() => setAdding(true)} disabled={busy}>Add another instance</Button>
              )}
            </CardContent>
          </Card>
        )}

        {status.connected && (
          <div className="rounded-lg border p-4 text-sm">
            <p className="font-medium">Who can use these instances</p>
            <p className="text-muted-foreground mt-1">
              {admin ? (
                <>
                  Everyone in your organization can use an instance until you limit it to specific teams in{" "}
                  <Link href="/settings?tab=organization" className="text-blue-600 hover:underline">
                    Settings, Organization, Access
                  </Link>
                  . Each instance can be limited separately. A role or team that has Redis limits does not get an
                  instance you add later until you grant it there.
                </>
              ) : (
                "You see the instances your team can use. An admin decides which teams can use each one."
              )}
            </p>
          </div>
        )}
      </div>

      <AlertDialog open={removing !== null} onOpenChange={(open) => { if (!open) setRemoving(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Remove {removing?.displayName}?</AlertDialogTitle>
            <AlertDialogDescription>
              Aurora forgets this instance&apos;s login and stops reading it. Nothing changes on the instance itself,
              and you can add it again at any time.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={() => void remove()} className="bg-destructive text-destructive-foreground hover:bg-destructive/90">
              Remove
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </ConnectorAuthGuard>
  );
}
