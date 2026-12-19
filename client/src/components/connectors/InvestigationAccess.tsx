"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { AlertTriangle, CheckCircle2, ExternalLink, Loader2 } from "lucide-react";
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
import { useToast } from "@/hooks/use-toast";
import { commandPolicyService } from "@/lib/services/command-policies";
import type { InvestigationState, webhookAlertSourceService } from "@/lib/services/webhook-alert-source";
import { getUserFriendlyError } from "@/lib/utils";
import type { ConnectionPhase, InvestigatedSource } from "@/lib/webhook-alert-sources";

type Service = ReturnType<typeof webhookAlertSourceService>;

const TOKENS_URL = "https://vercel.com/account/tokens";
const CARD_ID = "investigation-access";
// "Keep the current token" goes back to the button that opened the form.
const REPLACE_ID = "investigation-access-replace";
// The same rule the command policy templates carry. An organization whose
// allow list was set up before Vercel existed does not have it.
const READ_RULE = {
  mode: "allow" as const,
  pattern: String.raw`^(vercel|vc)\s+(logs|metrics|list|ls|inspect|alerts)\b`,
  description: "Vercel read-only operations",
  priority: 138,
};

// A dialog opened from state, not from a trigger, gives focus back to nobody.
// This returns it to the control that opened the dialog, or to *fallbackId*
// when that control is gone (the connection it belonged to was removed).
export function useReturnFocus(fallbackId: string) {
  const opener = useRef<HTMLElement | null>(null);
  return {
    remember: () => { opener.current = document.activeElement as HTMLElement | null; },
    restore: (event?: Event) => {
      event?.preventDefault();
      const target = opener.current?.isConnected && !opener.current.hasAttribute("disabled")
        ? opener.current : document.getElementById(fallbackId);
      target?.focus();
    },
  };
}

function Ready({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <p className="flex items-start gap-2 text-sm">
      <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-green-600 dark:text-green-500" />
      <span>{children}</span>
    </p>
  );
}

function NotReady({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <p className="flex items-start gap-2 rounded-md border border-amber-500/50 bg-amber-500/10 p-3 text-sm">
      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
      <span>{children}</span>
    </p>
  );
}

// Another connector gives the access: nothing to save here, only to say where it stands.
function ConnectorAccess({ source, state }: Readonly<{ source: InvestigatedSource; state: InvestigationState }>) {
  const connector = connectorOf(source);
  if (state.ready) {
    return <Ready>{connector.name} is connected, so an investigation reads {source.investigation.reads}.</Ready>;
  }
  return (
    <div className="space-y-4">
      <NotReady>
        <span className="font-medium">{connector.name} is not connected.</span> {source.investigation.without}
      </NotReady>
      <p className="text-sm">
        {connector.name} is a separate connector. Connect it with access to {connector.scope}.
      </p>
      <Link href={connector.href} className={buttonVariants()}>
        Connect {connector.name}
      </Link>
    </div>
  );
}

function TokenForm({ source, service, savedTeam, replacing, onSaved, onCancel }: Readonly<{
  source: InvestigatedSource;
  service: Service;
  savedTeam: string;
  replacing: boolean;
  onSaved: (state: InvestigationState) => void;
  onCancel: () => void;
}>) {
  const { toast } = useToast();
  const [token, setToken] = useState("");
  const [team, setTeam] = useState(savedTeam);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const errorBox = useRef<HTMLParagraphElement>(null);
  // The answer can land below the fold, where nothing would seem to have happened.
  // The button is disabled while Vercel is asked, which drops focus: put it on
  // the field the answer is about.
  useEffect(() => {
    if (!error) return;
    errorBox.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    document.getElementById(`${source.id}-access-token`)?.focus({ preventScroll: true });
  }, [error, source.id]);

  // An answer about what was typed before says nothing about what is typed now.
  const edit = (set: (value: string) => void, value: string) => {
    set(value);
    setError(null);
  };

  const save = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy || !token.trim()) return;
    setBusy(true);
    setError(null);
    try {
      onSaved(await service.saveAccessToken(token.trim(), team.trim()));
      toast({ title: "Access token saved", description: `Aurora can now read from ${source.name} during an investigation.` });
    } catch (err: unknown) {
      // Shown beside the fields: the fix is usually the token or the team just typed.
      setError(getUserFriendlyError(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className="space-y-4" onSubmit={(event) => void save(event)}>
      <NotReady>
        <span className="font-medium">Vercel tokens are not read-only:</span> this token can change anything in
        its scope. Aurora runs only read commands with it, so keep its scope to one team or project.
      </NotReady>
      <ol className="list-decimal list-inside space-y-2 text-sm">
        <li>
          In Vercel, open{" "}
          <a href={TOKENS_URL} target="_blank" rel="noopener noreferrer" className="text-blue-600 hover:underline inline-flex items-center gap-1">
            Account Settings, then Tokens <ExternalLink className="h-3 w-3" />
          </a>
          , and create a token.
        </li>
        <li>
          Under Scope, choose the team these alerts come from, or one project in it.{" "}
          <span className="font-medium">Do not choose Full Account.</span>
        </li>
        <li>
          Choose an expiration you are comfortable with. When the token expires, investigations go back to
          the alert alone until you save a new one.
        </li>
        <li>Copy the token (Vercel shows it once), paste it below and enter the team.</li>
      </ol>
      <div className="space-y-2">
        <Label htmlFor={`${source.id}-access-token`}>Access token</Label>
        <Input
          id={`${source.id}-access-token`}
          type="password"
          autoComplete="off"
          placeholder="Paste the token Vercel showed"
          // Opened on request: the field is what was asked for.
          autoFocus={replacing}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? `${source.id}-token-error` : undefined}
          value={token}
          readOnly={busy}
          aria-busy={busy}
          className={busy ? "opacity-60" : undefined}
          onChange={(e) => edit(setToken, e.target.value)}
        />
      </div>
      <div className="space-y-2">
        <Label htmlFor={`${source.id}-team`}>Team slug or ID</Label>
        <Input
          id={`${source.id}-team`}
          autoComplete="off"
          placeholder="my-team"
          aria-describedby={`${source.id}-team-hint`}
          value={team}
          readOnly={busy}
          aria-busy={busy}
          className={busy ? "opacity-60" : undefined}
          onChange={(e) => edit(setTeam, e.target.value)}
        />
        <p id={`${source.id}-team-hint`} className="text-xs text-muted-foreground">
          The slug is the last part of the team&apos;s URL, vercel.com/<span className="font-medium">my-team</span>;
          the ID starts with team_ and is in the team&apos;s Settings, under General. Pasting the team&apos;s URL
          works too. Leave it empty only for a Full Account token (not recommended).
        </p>
      </div>
      <p className="text-xs text-muted-foreground">
        Aurora checks the token with Vercel before saving it, stores it encrypted and never shows it again.
        {replacing && " The saved token stays in use until a new one is accepted."}
      </p>
      {error && (
        <p ref={errorBox} id={`${source.id}-token-error`} role="alert" className="scroll-mb-24 rounded-md border border-red-500/50 bg-red-500/10 p-3 text-sm">
          {error} Nothing was saved.
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" disabled={busy || !token.trim()}>
          {busy && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
          {busy ? "Checking with Vercel" : "Check and save token"}
        </Button>
        {replacing && (
          <Button type="button" variant="outline" onClick={onCancel} disabled={busy}>
            Keep the current token
          </Button>
        )}
      </div>
    </form>
  );
}

function TokenAccess({ source, state, service, onChange }: Readonly<{
  source: InvestigatedSource;
  state: InvestigationState;
  service: Service;
  onChange: (state: InvestigationState) => void;
}>) {
  const { toast } = useToast();
  const [replacing, setReplacing] = useState(false);
  const [confirmingRemoval, setConfirmingRemoval] = useState(false);
  const [busy, setBusy] = useState(false);
  const saved = state.ready || Boolean(state.blockedByPolicy);
  const focus = useReturnFocus(CARD_ID);
  const backToCard = () => setTimeout(() => document.getElementById(CARD_ID)?.focus(), 0);

  const run = async (action: () => Promise<void>, failure: string, hint = "") => {
    setBusy(true);
    try {
      await action();
    } catch (err: unknown) {
      toast({ title: failure, description: `${getUserFriendlyError(err)}${hint}`, variant: "destructive" });
    } finally {
      setBusy(false);
    }
  };

  const allow = () => run(async () => {
    await commandPolicyService.createPolicy(READ_RULE);
    const next = await service.getStatus();
    if (next?.investigation) onChange(next.investigation);
    // The button that was pressed is gone once the rule exists.
    backToCard();
    toast({
      title: "Allow rule added",
      description: `"${READ_RULE.description}" is now on your organization's allow list. Remove it in Settings, Security.`,
    });
  }, "Could not add the allow rule", " Changing the command policy needs an admin.");

  const remove = () => run(async () => {
    onChange(await service.removeAccessToken());
    toast({ title: "Access token removed", description: `${source.name} alerts are not affected.` });
  }, "Failed to remove the access token").finally(() => setConfirmingRemoval(false));

  if (!saved || replacing) {
    return (
      <TokenForm
        source={source}
        service={service}
        savedTeam={state.team ?? ""}
        replacing={replacing}
        onSaved={(next) => { setReplacing(false); onChange(next); backToCard(); }}
        onCancel={() => { setReplacing(false); setTimeout(() => document.getElementById(REPLACE_ID)?.focus(), 0); }}
      />
    );
  }
  return (
    <div className="space-y-4">
      {state.ready ? (
        <Ready>
          An access token is saved{state.team ? ` for the team ${state.team}` : ""}, so an investigation reads{" "}
          {source.investigation.reads}. If the token expires or is revoked in {source.name}, the report says
          that {source.name} could not be checked.
        </Ready>
      ) : (
        <NotReady>
          <span className="font-medium">
            The token is saved{state.team ? ` for the team ${state.team}` : ""}. One more step:
          </span>{" "}
          your organization lets Aurora
          run only the commands on its allow list, and the {source.name} read commands (logs, metrics, list,
          inspect, alerts) are not on it yet. Adding them puts one rule on the allow list for the whole
          organization, and needs an admin. It can be removed in{" "}
          <Link href="/settings?tab=security" className="font-medium text-blue-600 hover:underline">
            Settings, Security, Command Policies
          </Link>
          .
        </NotReady>
      )}
      <div className="flex flex-wrap gap-2">
        {state.blockedByPolicy && (
          <Button onClick={() => void allow()} disabled={busy} className="h-auto min-h-9 whitespace-normal text-left">
            Add {source.name} read commands to the allow list
          </Button>
        )}
        <Button id={REPLACE_ID} variant="outline" onClick={() => setReplacing(true)} disabled={busy}>
          Replace token
        </Button>
        <Button variant="outline" onClick={() => { focus.remember(); setConfirmingRemoval(true); }} disabled={busy}>
          Remove token
        </Button>
      </div>
      <AlertDialog open={confirmingRemoval} onOpenChange={(open) => { if (!open) setConfirmingRemoval(false); }}>
        <AlertDialogContent onCloseAutoFocus={focus.restore}>
          <AlertDialogHeader>
            <AlertDialogTitle>Remove the access token?</AlertDialogTitle>
            <AlertDialogDescription>
              Investigations go back to the alert and your other connected tools. {source.name} alerts are not
              affected. To undo this you need a new token from {source.name}: Aurora cannot show the saved one.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy}>Keep it</AlertDialogCancel>
            <AlertDialogAction
              className={buttonVariants({ variant: "destructive" })}
              onClick={(e) => { e.preventDefault(); void remove(); }}
              disabled={busy}
            >
              Remove token
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}

const DOT = { ok: "bg-green-500", todo: "bg-amber-500", off: "bg-muted-foreground/50" };

function SummaryRow({ tone, label, value, href }: Readonly<{
  tone: keyof typeof DOT;
  label: string;
  value: string;
  href?: string;
}>) {
  return (
    <div className="flex items-baseline gap-x-2">
      <span className={`h-2 w-2 shrink-0 -translate-y-px rounded-full ${DOT[tone]}`} aria-hidden />
      <div className="flex min-w-0 flex-wrap gap-x-2">
      <dt className="font-medium">{label}</dt>
      <dd className="text-muted-foreground">
        {href ? (
          <a
            href={href}
            className="underline underline-offset-2 hover:text-foreground"
            // The next Tab should start in the card, not back at the top of the page.
            onClick={() => document.getElementById(href.slice(1))?.focus({ preventScroll: true })}
          >
            {value}
          </a>
        ) : value}
      </dd>
      </div>
    </div>
  );
}

function investigating(source: InvestigatedSource, state: InvestigationState): [keyof typeof DOT, string] {
  if (state.ready) return ["ok", "Yes"];
  if (state.blockedByPolicy) return ["todo", "Not yet: needs an allow rule"];
  // An optional token that was never saved is a choice, not a fault.
  return source.investigation.access === "token"
    ? ["off", "No token saved (optional)"]
    : ["todo", `No: ${connectorOf(source).name} is not connected`];
}

function connectorOf(source: InvestigatedSource) {
  // Every source with access 'connector' names one; the fallback only keeps the page readable.
  return source.investigation.connector ?? { name: "The cloud connector", href: "/connectors", scope: "the account named in the alerts" };
}

const RECEIVING: Record<ConnectionPhase, [keyof typeof DOT, string]> = {
  connected: ["ok", "Yes"],
  waiting: ["todo", "Not yet: waiting for the first request"],
  none: ["off", "Not set up"],
};

// The two things the page is about, side by side: one being done says nothing of the other.
export function AccessSummary({ source, phase, state }: Readonly<{
  source: InvestigatedSource;
  phase: ConnectionPhase;
  state: InvestigationState;
}>) {
  const [receivingTone, generic] = RECEIVING[phase];
  // The page's own name for what it waits for ("the first alert", "a test request").
  const receiving = phase === "waiting" ? `Not yet: ${source.waitingTitle.toLowerCase()}` : generic;
  const [tone, value] = investigating(source, state);
  return (
    <dl className="space-y-1 rounded-md border p-3 text-sm">
      <SummaryRow tone={receivingTone} label="Receiving alerts:" value={receiving} />
      <SummaryRow
        tone={tone}
        label={`Can investigate ${source.investigation.where}:`}
        value={value}
        href={showsAccessCard(source, phase) ? `#${CARD_ID}` : undefined}
      />
    </dl>
  );
}

// A token belongs to alerts that are set up. Another connector can be connected at any time.
export function showsAccessCard(source: InvestigatedSource, phase: ConnectionPhase): boolean {
  return phase !== "none" || source.investigation.access === "connector";
}

// Before the alerts are set up: that there is a second part, so it is no surprise later.
export function InvestigationNote({ source }: Readonly<{ source: InvestigatedSource }>) {
  return (
    <p className="text-sm text-muted-foreground">
      Once alerts are set up below, you can also let Aurora look {source.investigation.where}, so an
      investigation can read {source.investigation.reads}. That part is optional.
    </p>
  );
}

// Whether Aurora can look into an alert, shown apart from whether it receives one.
export function InvestigationAccess({ source, state, service, onChange }: Readonly<{
  source: InvestigatedSource;
  state: InvestigationState;
  service: Service;
  onChange: (state: InvestigationState) => void;
}>) {
  const byToken = source.investigation.access === "token";
  return (
    <Card id={CARD_ID} tabIndex={-1} className="outline-none">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2">
          Let Aurora look {source.investigation.where}
          {byToken && (
            <span className="rounded-full border px-2 py-0.5 text-xs font-normal text-muted-foreground">Optional</span>
          )}
        </CardTitle>
        <CardDescription>
          Separate from receiving alerts. The alert says what fired; to find out why, an investigation reads{" "}
          {source.investigation.reads}
          {byToken ? " with an access token." : ` through the ${connectorOf(source).name} connector.`}
          {byToken && !state.ready && !state.blockedByPolicy && ` ${source.investigation.without}`}
        </CardDescription>
      </CardHeader>
      <CardContent>
        {byToken
          ? <TokenAccess source={source} state={state} service={service} onChange={onChange} />
          : <ConnectorAccess source={source} state={state} />}
      </CardContent>
    </Card>
  );
}
