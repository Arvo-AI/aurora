"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Image from "next/image";
import Link from "next/link";
import { AlertTriangle, CheckCircle2, Copy, ExternalLink, Eye, EyeOff, Loader2, RefreshCw } from "lucide-react";
import { AlertThreadReplyToggle, repliesInThread } from "@/components/connectors/AlertThreadReplyToggle";
import ConnectorAuthGuard from "@/components/connectors/ConnectorAuthGuard";
import { AccessSummary, InvestigationAccess, InvestigationNote, showsAccessCard, useReturnFocus } from "@/components/connectors/InvestigationAccess";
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
import { Button, buttonVariants } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useUser } from "@/hooks/useAuthHooks";
import { useConnectorAuth } from "@/hooks/use-connector-auth";
import { useToast } from "@/hooks/use-toast";
import { webhookAlertSourceService, type WebhookAlertSourceStatus } from "@/lib/services/webhook-alert-source";
import { isAdmin } from "@/lib/roles";
import { copyToClipboard, getUserFriendlyError } from "@/lib/utils";
import {
  connectionPhase,
  copyFields,
  investigates,
  type ConnectionPhase,
  type WebhookAlertSource,
  type WebhookDetails,
} from "@/lib/webhook-alert-sources";

const WAITING_POLL_MS = 5000;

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

function SetupSteps({ source }: Readonly<{ source: WebhookAlertSource }>) {
  return (
    <>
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
        {source.docsLabel ?? `${source.name} webhook documentation`} <ExternalLink className="h-3 w-3" />
      </a>
    </>
  );
}

function WebhookDetailsBody({ source, loading, details, onCopy }: Readonly<{
  source: WebhookAlertSource;
  loading: boolean;
  details: WebhookDetails | null;
  onCopy: (value: string, label: string) => void;
}>) {
  if (loading) {
    return (
      <div className="flex items-center gap-2 text-muted-foreground text-sm">
        <Loader2 className="h-4 w-4 animate-spin" />
        Loading webhook details...
      </div>
    );
  }
  if (!details) {
    return <p className="text-sm text-muted-foreground">Unable to load webhook details. Please try refreshing.</p>;
  }
  return (
    <div className="space-y-4">
      {copyFields(source, details).map((field) => (
        <CopyRow key={field.label} {...field} onCopy={onCopy} />
      ))}
    </div>
  );
}

const when = (iso: string) => new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

// What the page has to say about the state it is in: what to do while
// waiting, a request that was refused, and what "Connected" does not cover.
function StateNotice({ source, status, secretChanged, admin }: Readonly<{
  source: WebhookAlertSource;
  status: WebhookAlertSourceStatus | null;
  secretChanged: boolean;
  // What to do while waiting is the admin's to do.
  admin: boolean;
}>) {
  const phase = connectionPhase(status);
  if (phase === "connected") {
    return (
      <p className="text-sm">
        Connected{status?.connectedBy && ` by ${status.connectedBy}`}
        {status?.verifiedAt && ` since ${when(status.verifiedAt)}`}.{" "}
        {source.connectedNote}{" "}
        <Link href="/incidents" className="text-blue-600 hover:underline">
          View incidents
        </Link>
      </p>
    );
  }
  if (phase !== "waiting" || !admin) return null;
  return (
    <>
      <output className="block rounded-md border border-amber-500/50 bg-amber-500/10 p-3 text-sm">
        <span className="font-medium">Not connected yet.</span>{" "}
        {secretChanged ? source.afterNewSecret : source.firstRequest} This page updates by itself.
      </output>
      {status?.rejectedAt && (
        <p role="alert" className="flex items-start gap-2 rounded-md border border-red-500/50 bg-red-500/10 p-3 text-sm">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-red-600 dark:text-red-400" />
          <span>
            Aurora refused a request on {when(status.rejectedAt)}: {source.rejected}
          </span>
        </p>
      )}
    </>
  );
}

type Confirm = "rotate" | "disconnect";

function confirmTexts(kind: Confirm, source: WebhookAlertSource, firstSetup: boolean) {
  const secretName = source.secretLabel.toLowerCase();
  if (kind === "rotate") {
    return {
      title: `Rotate the ${secretName}?`,
      body: `The current ${secretName} stops working immediately. ${source.wording?.afterRotate ?? `${source.name} alerts are refused until you update it there.`}`,
      keep: "Cancel",
      action: "Rotate",
      destructive: false,
    };
  }
  return {
    title: firstSetup ? "Cancel the setup?" : `Disconnect ${source.name}?`,
    body: `Aurora deletes the ${secretName}${source.investigation?.access === "token" ? " and any access token saved here" : ""} and refuses every ${source.name} alert from then on. ${source.wording?.onDisconnect ?? `Remove the webhook in ${source.name} as well, so it stops sending.`}`,
    keep: "Keep it",
    action: firstSetup ? "Cancel setup" : "Disconnect",
    destructive: true,
  };
}

function ConfirmDialog({ texts, busy, onClose, onConfirm, onClosed }: Readonly<{
  texts: ReturnType<typeof confirmTexts> | null;
  busy: boolean;
  onClose: () => void;
  onConfirm: () => void;
  onClosed: (event: Event) => void;
}>) {
  return (
    <AlertDialog open={texts !== null} onOpenChange={(open) => { if (!open) onClose(); }}>
      <AlertDialogContent onCloseAutoFocus={onClosed}>
        <AlertDialogHeader>
          <AlertDialogTitle>{texts?.title}</AlertDialogTitle>
          <AlertDialogDescription>{texts?.body}</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel disabled={busy}>{texts?.keep}</AlertDialogCancel>
          <AlertDialogAction
            className={texts?.destructive ? buttonVariants({ variant: "destructive" }) : undefined}
            onClick={(e) => { e.preventDefault(); onConfirm(); }}
            disabled={busy}
          >
            {texts?.action}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

function Actions({ source, hasSecret, firstSetup, replacing, busy, start, onStart, onToggleReplace, onAsk }: Readonly<{
  source: WebhookAlertSource;
  hasSecret: boolean;
  firstSetup: boolean;
  replacing: boolean;
  busy: boolean;
  // The button that stores a secret, when the state calls for one.
  start: { label: string; ready: boolean } | null;
  onStart: () => void;
  onToggleReplace: () => void;
  onAsk: (kind: Confirm) => void;
}>) {
  const secretName = source.secretLabel.toLowerCase();
  const pasted = source.secret === "pasted";
  return (
    <div className="flex flex-wrap gap-2 pt-2">
      {start && (
        <Button onClick={onStart} disabled={busy || !start.ready}>
          {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
          {start.label}
        </Button>
      )}
      {hasSecret && pasted && (
        <Button variant="outline" onClick={onToggleReplace} disabled={busy}>
          {!replacing && <RefreshCw className="mr-2 h-4 w-4" />}
          {replacing ? "Keep the current one" : `Replace ${secretName}`}
        </Button>
      )}
      {hasSecret && !pasted && !firstSetup && (
        <Button variant="outline" onClick={() => onAsk("rotate")} disabled={busy}>
          <RefreshCw className="mr-2 h-4 w-4" />
          Rotate {secretName}
        </Button>
      )}
      {hasSecret && (
        <Button variant={firstSetup ? "outline" : "destructive"} onClick={() => onAsk("disconnect")} disabled={busy}>
          {firstSetup ? "Cancel setup" : `Disconnect ${source.name}`}
        </Button>
      )}
    </div>
  );
}

function Intro({ source, admin, phase, status, mustCreateFirst }: Readonly<{
  source: WebhookAlertSource;
  admin: boolean;
  phase: ConnectionPhase;
  status: WebhookAlertSourceStatus | null;
  mustCreateFirst: boolean;
}>) {
  const connectedBy = status?.connectedBy;
  const secretName = source.secretLabel.toLowerCase();
  if (!admin) {
    // Setting it up and changing it are an admin's: say who to ask and what to
    // expect, not steps this member cannot take.
    const whose = connectedBy ? connectedBy + "’s" : "the connecting admin’s";
    const text: Record<ConnectionPhase, string> = {
      none: `Ask an admin of your organization to set up ${source.name} alerts. Only an admin can, because alerts are investigated with the access of the admin who connects ${source.name}.`,
      waiting: `${connectedBy ?? "An admin"} is setting up ${source.name} alerts. This page updates by itself once ${source.name} sends its first request.`,
      connected: `Alerts are investigated with ${whose} access. Only an admin can change or disconnect ${source.name} alerts.`,
    };
    return <p className="text-sm">{text[phase]}</p>;
  }
  if (phase !== "none") {
    if (status?.connectedByYou || !connectedBy) return null;
    // Another admin's connection: changing its secret makes it this admin's.
    return (
      <p className="text-sm">
        Alerts are investigated with {connectedBy}’s access. If you change the {secretName}, they are
        investigated with yours.
      </p>
    );
  }
  return (
    <>
      {mustCreateFirst && (
        <p className="text-sm">
          {source.wording?.intro ??
            `Start by creating the endpoint URL and ${secretName} that ${source.name} needs. Aurora then shows them with the steps to follow. Nothing is connected until ${source.name} sends its first request.`}
        </p>
      )}
      <p className="text-sm">Alerts from {source.name} are investigated with your access.</p>
    </>
  );
}

function SecretInput({ source, replacing, value, onChange, onEnter }: Readonly<{
  source: WebhookAlertSource;
  replacing: boolean;
  value: string;
  onChange: (value: string) => void;
  onEnter: () => void;
}>) {
  return (
    <div className="space-y-2">
      <Label htmlFor={`${source.id}-signing-secret`}>
        {replacing ? `New ${source.secretLabel.toLowerCase()}` : source.secretLabel}
      </Label>
      <Input
        id={`${source.id}-signing-secret`}
        type="password"
        autoComplete="off"
        placeholder={`Paste the secret ${source.name} showed when the webhook was created`}
        value={value}
        // "Replace" was just chosen: the new secret is what the user came to type.
        autoFocus={replacing}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => { if (e.key === "Enter") onEnter(); }}
      />
      <p className="text-xs text-muted-foreground">
        Aurora checks every request&apos;s signature against it and never shows it again.
      </p>
    </div>
  );
}

// The platform's first request arrives at the backend, not here, so ask until
// it has. A read that began before a change on the page (counted in *changes*)
// is dropped.
function useWaitingPoll(
  waiting: boolean,
  service: ReturnType<typeof webhookAlertSourceService>,
  changes: { current: number },
  onStatus: (status: WebhookAlertSourceStatus) => void,
) {
  useEffect(() => {
    if (!waiting) return;
    const timer = setInterval(async () => {
      if (document.hidden) return;
      const asked = changes.current;
      const next = await service.getStatus();
      if (next && asked === changes.current) onStatus(next);
    }, WAITING_POLL_MS);
    return () => clearInterval(timer);
  }, [waiting, service, changes, onStatus]);
}

export function WebhookAlertSourceSetup({ source }: Readonly<{ source: WebhookAlertSource }>) {
  const { toast } = useToast();
  // Whoever holds the secret can post alerts that are investigated with the
  // access of the admin who connected the source, so only admins see it.
  const { user } = useUser();
  const admin = isAdmin(user?.role);
  const service = useMemo(() => webhookAlertSourceService(source.id), [source.id]);
  const [busy, setBusy] = useState(false);
  const [details, setDetails] = useState<WebhookDetails | null>(null);
  const [detailsLoading, setDetailsLoading] = useState(true);
  const [signingSecret, setSigningSecret] = useState("");
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  // A connected platform's secret is replaced only on request, not offered by default.
  const [replacing, setReplacing] = useState(false);
  // A secret that was in use was changed on this page: the platform is set up
  // and only has to learn the new value, which is not the first-time setup.
  const [secretChanged, setSecretChanged] = useState(false);
  const pasted = source.secret === "pasted";
  const secretName = source.secretLabel.toLowerCase();
  const cardId = `${source.id}-setup`;
  const focus = useReturnFocus(cardId);
  // After the card's content is replaced, the keyboard continues from the card.
  const focusCard = () => setTimeout(() => document.getElementById(cardId)?.focus(), 0);

  const { status, isCheckingStatus, updateLocalState, disconnect } =
    useConnectorAuth<WebhookAlertSourceStatus>({
      cacheKey: `${source.id}_connection_status`,
      storageKey: source.storageKey,
      fetchStatus: () => service.getStatus(),
      disconnectPath: `/api/connected-accounts/${source.id}`,
    });

  const phase = connectionPhase(status);
  const waiting = phase === "waiting";
  const connected = phase === "connected";
  const firstSetup = waiting && !secretChanged;
  // The URL, the secret, rotation and disconnect are needed while waiting too:
  // they are how the platform gets set up.
  const hasSecret = phase !== "none";

  // What an investigation can read is its own question, asked once the
  // alerts are being set up.
  const investigated = investigates(source) && status?.investigation
    ? { source, state: status.investigation }
    : null;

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
  const showDetails = admin && (hasSecret || pasted);
  useEffect(() => {
    if (isCheckingStatus || !showDetails) return;
    void loadDetails();
  }, [isCheckingStatus, showDetails, hasSecret, loadDetails]);

  const announce = useCallback(() => {
    globalThis.dispatchEvent(new CustomEvent("providerStateChanged"));
    globalThis.dispatchEvent(new CustomEvent(source.stateEvent));
  }, [source.stateEvent]);

  // A status read that began before a change on this page describes the
  // connection as it was. Each change moves this on, and a read that started
  // under an older value is dropped: it would show "Connected" again after a
  // rotation, and nothing would correct it, since the page stops asking once
  // connected.
  const changes = useRef(0);
  // The status as of the latest render. A token save that finishes after a
  // rotation or a disconnect must add to that, not to the status it began with.
  const latestStatus = useRef(status);
  latestStatus.current = status;
  const changed = (next: WebhookAlertSourceStatus) => {
    changes.current += 1;
    updateLocalState(next);
  };

  useWaitingPoll(waiting, service, changes, updateLocalState);

  const wasWaiting = useRef(false);
  useEffect(() => {
    if (wasWaiting.current && connected) {
      announce();
      toast({
        title: `${source.name} is connected`,
        description: `Aurora received a verified request from ${source.name}. Its alerts will open incidents.`,
      });
    }
    wasWaiting.current = waiting;
  }, [connected, waiting, announce, toast, source.name]);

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
      const result = await service.connect(pasted ? signingSecret.trim() : undefined);
      setSecretChanged(connected && !result.connected);
      // Storing a secret changes nothing about investigating.
      changed({ ...result, investigation: status?.investigation });
      setSigningSecret("");
      setReplacing(false);
      focusCard();
      announce();
      // What to do next is on the page itself, so the toast only confirms.
      if (result.connected) toast({ title: "Secret unchanged", description: `${source.name} is still connected.` });
      else toast({ title: pasted ? `${source.secretLabel} saved` : `Endpoint URL and ${secretName} created` });
    }, `Failed to connect ${source.name}`);

  const handleDisconnect = () =>
    run(async () => {
      await disconnect();
      // Only once it has gone: a load still pending must finish if this failed.
      changes.current += 1;
      latestLoad.current += 1;
      setDetails(null);
      setDetailsLoading(false);
      setReplacing(false);
      setSecretChanged(false);
      // What an investigation can read outlives the connection (another
      // connector may give it), so it is read again, not dropped with it.
      const after = await service.getStatus();
      if (after) updateLocalState(after);
      announce();
      toast(firstSetup
        ? { title: "Setup cancelled", description: `Aurora deleted the ${secretName}.` }
        : { title: "Disconnected", description: `Aurora no longer accepts ${source.name} alerts.` });
    }, firstSetup ? "Failed to cancel the setup" : `Failed to disconnect ${source.name}`).finally(() => setConfirm(null));

  const handleRotate = () =>
    run(async () => {
      await service.rotateSecret();
      setSecretChanged(connected);
      // Nothing has been checked against the new secret, so it is waiting
      // again. Said here, not read back: a failed read would leave "Connected".
      changed({ connected: false, pending: true, connectedAt: status?.connectedAt, investigation: status?.investigation });
      await loadDetails();
      announce();
      toast({ title: `New ${secretName} created`, description: source.wording?.afterRotate ?? `Update it in ${source.name}: the old one no longer works.` });
    }, `Failed to rotate the ${secretName}`).finally(() => setConfirm(null));

  const copy = async (value: string, label: string) => {
    try {
      await copyToClipboard(value);
      toast({ title: "Copied", description: `${label} copied to clipboard` });
    } catch {
      toast({ title: "Copy failed", description: `Could not copy ${label}`, variant: "destructive" });
    }
  };

  let title = `Set up ${source.name} alerts`;
  if (connected) title = "Connected";
  else if (waiting) title = source.waitingTitle;

  // Nothing is connected by this button: it only makes the secret exist.
  let startLabel = source.wording?.create ?? `Create endpoint URL and ${secretName}`;
  if (pasted) startLabel = hasSecret ? `Replace ${secretName}` : `Save ${secretName}`;

  // A minted secret has to exist before the steps can be followed: they ask for it.
  const mustCreateFirst = phase === "none" && !pasted;
  // Nothing in the steps is left to do: they stay within reach, out of the way.
  // A pasted secret is the last step, so saving it finishes them.
  const stepsDone = connected || (pasted && hasSecret);
  const showSecretInput = admin && pasted && (!hasSecret || replacing);
  const steps = <SetupSteps source={source} />;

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
            {investigated && <AccessSummary source={investigated.source} phase={phase} state={investigated.state} />}
            {investigated && admin && !showsAccessCard(investigated.source, phase) && (
              <InvestigationNote source={investigated.source} />
            )}
            <Card id={cardId} tabIndex={-1} className="outline-none">
              <CardHeader>
                <CardTitle className="flex items-center gap-2">
                  {connected && <CheckCircle2 className="h-5 w-5 text-green-600 dark:text-green-500" />}
                  {waiting && <Loader2 className="h-5 w-5 animate-spin text-amber-600 dark:text-amber-400" />}
                  {title}
                </CardTitle>
                <CardDescription>
                  {source.wording?.delivers ?? `${source.name} sends its alerts to a webhook.`} Aurora opens an
                  incident for each and investigates it. {source.resolves}
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <StateNotice source={source} status={status} secretChanged={secretChanged} admin={admin} />

                <Intro source={source} admin={admin} phase={phase} status={status} mustCreateFirst={mustCreateFirst} />
                {admin && !mustCreateFirst && !stepsDone && steps}
                {admin && stepsDone && (
                  <details className="text-sm">
                    <summary className="cursor-pointer text-muted-foreground">Setup instructions</summary>
                    <div className="mt-3 space-y-4">{steps}</div>
                  </details>
                )}

                {showDetails && (
                  <WebhookDetailsBody source={source} loading={detailsLoading} details={details} onCopy={copy} />
                )}

                {showSecretInput && (
                  <SecretInput
                    source={source}
                    replacing={hasSecret}
                    value={signingSecret}
                    onChange={setSigningSecret}
                    onEnter={() => { if (!busy && signingSecret.trim()) void handleConnect(); }}
                  />
                )}

                {/* Only an admin may hold the secret, so only an admin creates or changes it. */}
                {admin && <Actions
                  source={source}
                  hasSecret={hasSecret}
                  firstSetup={firstSetup}
                  replacing={replacing}
                  busy={busy}
                  start={(!hasSecret || showSecretInput) ? { label: startLabel, ready: !pasted || Boolean(signingSecret.trim()) } : null}
                  onStart={handleConnect}
                  onToggleReplace={() => setReplacing((open) => !open)}
                  onAsk={(kind) => { focus.remember(); setConfirm(kind); }}
                />}
              </CardContent>
            </Card>
            {investigated && showsAccessCard(investigated.source, phase) && (
              <InvestigationAccess
                source={investigated.source}
                state={investigated.state}
                service={service}
                onChange={(investigation) => {
                  const current = latestStatus.current;
                  if (current) changed({ ...current, investigation });
                }}
              />
            )}
            {connected && repliesInThread(source.id) && <AlertThreadReplyToggle source={source.id} />}
          </div>
        )}
      </div>

      <ConfirmDialog
        texts={confirm && confirmTexts(confirm, source, firstSetup)}
        busy={busy}
        onClose={() => setConfirm(null)}
        onConfirm={() => void (confirm === "disconnect" ? handleDisconnect() : handleRotate())}
        onClosed={focus.restore}
      />
    </ConnectorAuthGuard>
  );
}
