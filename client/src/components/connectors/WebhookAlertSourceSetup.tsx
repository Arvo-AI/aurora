"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Image from "next/image";
import { Copy, ExternalLink, Eye, EyeOff, Loader2, RefreshCw } from "lucide-react";
import { AlertThreadReplyToggle } from "@/components/connectors/AlertThreadReplyToggle";
import ConnectorAuthGuard from "@/components/connectors/ConnectorAuthGuard";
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
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useConnectorAuth } from "@/hooks/use-connector-auth";
import { useToast } from "@/hooks/use-toast";
import { webhookAlertSourceService, type WebhookAlertSourceStatus } from "@/lib/services/webhook-alert-source";
import { copyToClipboard, getUserFriendlyError } from "@/lib/utils";
import { copyFields, type WebhookAlertSource, type WebhookDetails } from "@/lib/webhook-alert-sources";

function CopyRow({ label, value, secret, onCopy }: Readonly<{
  label: string;
  value: string;
  secret: boolean;
  onCopy: (value: string, label: string) => void;
}>) {
  const [revealed, setRevealed] = useState(false);
  return (
    <div>
      <Label className="text-sm font-medium">{label}</Label>
      <div className="flex gap-2 mt-1">
        <code className="flex-1 p-2 bg-muted rounded text-xs break-all">
          {secret && !revealed ? "•".repeat(32) : value}
        </code>
        {secret && (
          <Button
            variant="outline"
            size="icon"
            aria-label={revealed ? `Hide ${label}` : `Reveal ${label}`}
            onClick={() => setRevealed((v) => !v)}
          >
            {revealed ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
          </Button>
        )}
        <Button variant="outline" size="icon" aria-label={`Copy ${label}`} onClick={() => onCopy(value, label)}>
          <Copy className="h-4 w-4" />
        </Button>
      </div>
    </div>
  );
}

export function WebhookAlertSourceSetup({ source }: Readonly<{ source: WebhookAlertSource }>) {
  const { toast } = useToast();
  const service = useMemo(() => webhookAlertSourceService(source.id), [source.id]);
  const [busy, setBusy] = useState(false);
  const [details, setDetails] = useState<WebhookDetails | null>(null);
  const [detailsLoading, setDetailsLoading] = useState(true);
  const [signingSecret, setSigningSecret] = useState("");
  const [confirmRotate, setConfirmRotate] = useState(false);
  const pasted = source.secret === "pasted";

  const { isConnected, isCheckingStatus, updateLocalState, disconnect } =
    useConnectorAuth<WebhookAlertSourceStatus>({
      cacheKey: `${source.id}_connection_status`,
      storageKey: source.storageKey,
      fetchStatus: () => service.getStatus(),
      disconnectPath: `/api/connected-accounts/${source.id}`,
    });

  // Only the newest load may set the details: an earlier one that answers
  // late would put back a secret that was rotated, or details of a
  // connection that is gone.
  const latestLoad = useRef(0);
  const loadDetails = useCallback(async () => {
    const load = ++latestLoad.current;
    setDetailsLoading(true);
    const loaded = await service.getWebhookDetails();
    if (load !== latestLoad.current) return;
    setDetails(loaded);
    setDetailsLoading(false);
  }, [service]);

  // A minted secret exists only once connected. A platform that signs needs
  // the URL first: its secret is issued when the webhook is created.
  const showDetails = isConnected || pasted;
  useEffect(() => {
    if (isCheckingStatus || !showDetails) return;
    void loadDetails();
  }, [isCheckingStatus, showDetails, isConnected, loadDetails]);

  const announce = () => {
    globalThis.dispatchEvent(new CustomEvent("providerStateChanged"));
    globalThis.dispatchEvent(new CustomEvent(source.stateEvent));
  };

  const run = async (action: () => Promise<void>, failure: string) => {
    setBusy(true);
    try {
      await action();
    } catch (err: unknown) {
      console.error(`${source.name}: ${failure}`, err);
      toast({ title: failure, description: getUserFriendlyError(err), variant: "destructive" });
    } finally {
      setBusy(false);
    }
  };

  const handleConnect = () =>
    run(async () => {
      updateLocalState(await service.connect(pasted ? signingSecret.trim() : undefined));
      setSigningSecret("");
      announce();
      toast({ title: "Connected", description: `${source.name} alerts will open incidents in Aurora.` });
    }, `Failed to connect ${source.name}`);

  const handleDisconnect = () =>
    run(async () => {
      await disconnect();
      // Only once it has gone: a load still pending must finish if this failed.
      latestLoad.current += 1;
      setDetails(null);
      setDetailsLoading(false);
      announce();
      toast({ title: "Disconnected", description: `Aurora no longer accepts ${source.name} alerts.` });
    }, `Failed to disconnect ${source.name}`);

  const handleRotate = () =>
    run(async () => {
      await service.rotateSecret();
      await loadDetails();
      toast({ title: "Secret rotated", description: `Update it in ${source.name}: the old one no longer works.` });
    }, "Failed to rotate the secret").finally(() => setConfirmRotate(false));

  const copy = async (value: string, label: string) => {
    try {
      await copyToClipboard(value);
      toast({ title: "Copied", description: `${label} copied to clipboard` });
    } catch {
      toast({ title: "Copy failed", description: `Could not copy ${label}`, variant: "destructive" });
    }
  };

  let detailsBody: React.ReactNode = null;
  if (showDetails && detailsLoading) {
    detailsBody = (
      <div className="flex items-center gap-2 text-muted-foreground text-sm">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading webhook details...
      </div>
    );
  } else if (showDetails && !details) {
    detailsBody = <p className="text-sm text-muted-foreground">Unable to load webhook details. Please try refreshing.</p>;
  } else if (showDetails && details) {
    detailsBody = (
      <div className="space-y-4">
        {copyFields(source, details).map((field) => (
          <CopyRow key={field.label} {...field} onCopy={copy} />
        ))}
      </div>
    );
  }

  return (
    <ConnectorAuthGuard connectorName={source.name}>
      <div className="container mx-auto py-8 px-4 max-w-2xl">
        <div className="flex items-center gap-4 mb-6">
          <div className="flex items-center justify-center h-12 w-12 rounded-lg bg-white dark:bg-white p-1.5">
            <Image src={source.iconPath} alt={source.name} width={40} height={40} />
          </div>
          <div>
            <h1 className="text-3xl font-bold">{source.name}</h1>
            <p className="text-muted-foreground mt-0.5">{source.tagline}</p>
          </div>
        </div>

        {isCheckingStatus ? (
          <Card>
            <CardContent className="flex items-center justify-center py-12">
              <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
            </CardContent>
          </Card>
        ) : (
          <div className="space-y-6">
            <Card>
              <CardHeader>
                <CardTitle>{isConnected ? "Connected" : `Connect ${source.name}`}</CardTitle>
                <CardDescription>
                  {source.name} sends its alerts to a webhook. Aurora opens an incident for each and
                  investigates it. {source.resolves}
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <ol className="list-decimal list-inside space-y-1 text-sm text-muted-foreground">
                  {source.steps.map((step) => (
                    <li key={step}>{step}</li>
                  ))}
                </ol>
                <a
                  href={source.docsUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="inline-flex items-center gap-1 text-sm text-blue-600 hover:underline"
                >
                  {source.name} webhook documentation <ExternalLink className="h-3 w-3" />
                </a>

                {detailsBody}

                {pasted && (
                  <div className="space-y-2">
                    <Label htmlFor={`${source.id}-signing-secret`}>
                      {isConnected ? `Replace the ${source.secretLabel.toLowerCase()}` : source.secretLabel}
                    </Label>
                    <Input
                      id={`${source.id}-signing-secret`}
                      type="password"
                      autoComplete="off"
                      placeholder={`Paste the secret ${source.name} showed when the webhook was created`}
                      value={signingSecret}
                      onChange={(e) => setSigningSecret(e.target.value)}
                    />
                    <p className="text-xs text-muted-foreground">
                      Aurora checks every request&apos;s signature against it and never shows it again.
                    </p>
                  </div>
                )}

                <div className="flex flex-wrap gap-2 pt-2">
                  {(!isConnected || pasted) && (
                    <Button onClick={handleConnect} disabled={busy || (pasted && !signingSecret.trim())}>
                      {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                      {isConnected ? "Save secret" : "Connect"}
                    </Button>
                  )}
                  {isConnected && !pasted && (
                    <Button variant="outline" onClick={() => setConfirmRotate(true)} disabled={busy}>
                      <RefreshCw className="mr-2 h-4 w-4" />
                      Rotate secret
                    </Button>
                  )}
                  {isConnected && (
                    <Button variant="destructive" onClick={handleDisconnect} disabled={busy}>
                      Disconnect {source.name}
                    </Button>
                  )}
                </div>
              </CardContent>
            </Card>
            {isConnected && <AlertThreadReplyToggle source={source.id} />}
          </div>
        )}
      </div>

      <AlertDialog open={confirmRotate} onOpenChange={setConfirmRotate}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Rotate the secret?</AlertDialogTitle>
            <AlertDialogDescription>
              The current secret stops working immediately. {source.name} alerts are refused until
              you update it there.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy}>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={(e) => { e.preventDefault(); void handleRotate(); }} disabled={busy}>
              Rotate
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </ConnectorAuthGuard>
  );
}
