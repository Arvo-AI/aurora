"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import { Plus, Trash2, Copy, Loader2, Key, Check, RotateCw, CalendarClock } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { toast } from "@/hooks/use-toast";
import { getEnv } from "@/lib/env";
import type { OrgMember } from "@/components/OrgSettings";

interface McpToken {
  id: number;
  name: string;
  token_preview: string;
  created_at: string | null;
  last_used_at: string | null;
  expires_at: string | null;
  status: string;
  access: "full" | "read_only";
  note: string | null;
  owner_email: string | null;
  owner_name: string | null;
  owner_role: string | null;
  is_mine: boolean;
  issued: boolean;  // an admin holds the secret of its owner's token
  issued_by: string | null;
  issued_by_me: boolean;
}

type Access = McpToken["access"];

// Worded for the person the token acts as: the admin making it, or a member.
function accessOptions(member: OrgMember | null): { value: Access; label: string; hint: string }[] {
  if (!member) {
    return [
      { value: "full", label: "Your role", hint: "Can do what you can do in Aurora. Follows your role if it changes." },
      { value: "read_only", label: "Read-only", hint: "Limited to what a Viewer can do, whatever your role." },
    ];
  }
  const who = member.name || member.email;
  return [
    { value: "full", label: `${who}'s role`, hint: `Can do what they can do in Aurora (${member.role} now). Follows their role if it changes.` },
    { value: "read_only", label: "Read-only", hint: "Limited to what a Viewer can do, whatever their role." },
  ];
}

const NOTE_MAX = 500;

// Days until a new token stops working; null never expires; "custom" a chosen day.
type Lifetime = number | null | "custom";
const LIFETIME_OPTIONS: { days: Lifetime; label: string }[] = [
  { days: 30, label: "30 days" },
  { days: 90, label: "90 days" },
  { days: 365, label: "1 year" },
  { days: null, label: "Never" },
  { days: "custom", label: "Custom" },
];
const DEFAULT_LIFETIME = 90;

// A date input's value (YYYY-MM-DD) in the person's own time zone.
function localDay(d: Date) {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

// The end of a chosen day where the admin is, as the moment the token stops working.
function endOfDay(day: string): Date {
  const [y, m, d] = day.split("-").map(Number);
  return new Date(y, m - 1, d, 23, 59, 59);
}

function formatDate(iso: string | null) {
  if (!iso) return "--";
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}

function lifetimeHint(days: Lifetime | undefined, day: string) {
  if (days === undefined) return "Pick when it stops working.";
  if (days === null) return "Never expires: whoever holds it keeps access until someone revokes it.";
  if (days === "custom") return day ? `Stops working at the end of ${formatDate(endOfDay(day).toISOString())}.` : "Pick the last day it works.";
  return `Stops working on ${formatDate(new Date(Date.now() + days * 86_400_000).toISOString())}.`;
}

// When a choice would make it stop working, or null for never.
function lifetimeEnd(days: Lifetime, day: string): Date | null {
  if (days === null) return null;
  if (days === "custom") return endOfDay(day);
  return new Date(Date.now() + days * 86_400_000);
}

function lifetimeOk(days: Lifetime | undefined, day: string): days is Lifetime {
  if (days === undefined) return false;
  return days !== "custom" || (day >= localDay(new Date()) && endOfDay(day) > new Date());
}

function lifetimeBody(days: Lifetime, day: string) {
  return days === "custom" ? { expires_at: endOfDay(day).toISOString() } : { expires_days: days };
}

function LifetimePicker({ days, day, onDays, onDay }: Readonly<{
  days: Lifetime | undefined;
  day: string;
  onDays: (days: Lifetime) => void;
  onDay: (day: string) => void;
}>) {
  return (
    <div className="space-y-1.5">
      <div className="text-sm font-medium">Expires after</div>
      <div className="flex rounded-md border text-xs overflow-hidden w-fit">
        {LIFETIME_OPTIONS.map((o) => (
          <button
            key={o.label}
            type="button"
            onClick={() => onDays(o.days)}
            aria-pressed={days === o.days}
            className={`px-3 py-1.5 ${days === o.days ? "bg-muted font-medium" : "text-muted-foreground hover:bg-muted/50"}`}
          >
            {o.label}
          </button>
        ))}
      </div>
      {days === "custom" && (
        <Input
          type="date"
          aria-label="Last day it works"
          min={localDay(new Date())}
          value={day}
          onChange={(e) => onDay(e.target.value)}
          className="w-fit"
        />
      )}
      <p className="text-xs text-muted-foreground">{lifetimeHint(days, day)}</p>
    </div>
  );
}

// Where the HTTP API and the CLI find Aurora: the MCP server's port where the backend is reached by its own.
function apiUrl() {
  const backendUrl = (getEnv('NEXT_PUBLIC_BACKEND_URL') || 'http://localhost:5080').replace(/\/$/, '');
  return backendUrl.replace(/:\d+$/, ':8811');
}

function mcpConfigJson(token: string) {
  const backendUrl = (getEnv('NEXT_PUBLIC_BACKEND_URL') || 'http://localhost:5080').replace(/\/$/, '');
  const isLocal = /^https?:\/\/(localhost|127\.0\.0\.1)(:|$)/.test(backendUrl);
  const mcpUrl = isLocal ? apiUrl() : `${backendUrl}/mcp`;
  return JSON.stringify({
    mcpServers: {
      aurora: {
        url: mcpUrl,
        headers: { Authorization: `Bearer ${token}` },
      },
    },
  }, null, 2);
}

function copy(text: string, setCopied: (v: boolean) => void) {
  navigator.clipboard.writeText(text).then(
    () => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    },
    () => toast({ title: "Could not copy: select the text and copy it yourself", variant: "destructive" }),
  );
}

// A secret shown once, with the client configuration that uses it.
function SecretPanel({ token }: Readonly<{ token: string }>) {
  const [copiedToken, setCopiedToken] = useState(false);
  const [copiedConfig, setCopiedConfig] = useState(false);

  return (
    <div className="space-y-3">
      <div className="flex gap-2 min-w-0">
        <Input readOnly value={token} className="font-mono !text-[11px] min-w-0" />
        <Button size="icon" variant="outline" onClick={() => copy(token, setCopiedToken)} title="Copy token">
          {copiedToken ? <Check className="h-4 w-4 text-emerald-500" /> : <Copy className="h-4 w-4" />}
        </Button>
      </div>
      <div className="relative">
        <pre className="bg-muted rounded-md p-3 pr-10 text-xs font-mono overflow-x-auto whitespace-pre-wrap break-all max-h-48">{mcpConfigJson(token)}</pre>
        <Button
          size="icon"
          variant="ghost"
          className="absolute top-1.5 right-1.5 h-7 w-7"
          onClick={() => copy(mcpConfigJson(token), setCopiedConfig)}
          title="Copy configuration"
          aria-label="Copy configuration"
        >
          {copiedConfig ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
        </Button>
      </div>
      <p className="text-xs text-muted-foreground">
        Paste into <code className="text-[11px] bg-muted px-1 py-0.5 rounded">.cursor/mcp.json</code> (Cursor) or <code className="text-[11px] bg-muted px-1 py-0.5 rounded">claude_desktop_config.json</code> (Claude Desktop). Works with any MCP client.
        For the CLI and the HTTP API: <code className="text-[11px] bg-muted px-1 py-0.5 rounded break-all">export AURORA_API_KEY={token} AURORA_API_URL={apiUrl()}</code>
      </p>
    </div>
  );
}

function ownerName(t: McpToken) {
  return t.owner_name || t.owner_email || "its owner";
}

function expiryText(t: McpToken) {
  return t.expires_at ? `it stops working on ${formatDate(t.expires_at)}` : "it never expires";
}

function RotateButton({ token, busy, onRotate }: Readonly<{ token: McpToken; busy: boolean; onRotate: () => void }>) {
  const label = `Rotate the secret of “${token.name}”`;
  return (
    <AlertDialog>
      <AlertDialogTrigger asChild>
        <Button size="sm" variant="ghost" className="h-8 gap-1.5 px-2 text-xs text-muted-foreground" title={label} aria-label={label} disabled={busy}>
          {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RotateCw className="h-3.5 w-3.5" />}
          Rotate
        </Button>
      </AlertDialogTrigger>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Rotate this token?</AlertDialogTitle>
          <AlertDialogDescription>
            “{token.name}” gets a new secret, shown once to you{token.is_mine ? "" : ` to pass to ${ownerName(token)}`}.
            {token.status === "paused"
              ? " It does not work now, and works again with the new secret."
              : " Its current secret stops working at once, so MCP clients using it lose access until they get the new one."}
            {` Its name, access and expiry stay the same: rotating does not extend it, and ${expiryText(token)}.`}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction onClick={onRotate}>Rotate</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

function ExpiryButton({ token, onSaved }: Readonly<{ token: McpToken; onSaved: () => void }>) {
  const [open, setOpen] = useState(false);
  // Nothing is picked at first, so Save cannot change the date by accident.
  const [days, setDays] = useState<Lifetime | undefined>(undefined);
  const [day, setDay] = useState("");
  const [saving, setSaving] = useState(false);
  const label = `Change when “${token.name}” expires`;
  const chosen = lifetimeOk(days, day) ? lifetimeEnd(days, day) : undefined;
  const shortens = Boolean(chosen && token.status !== "expired" && (!token.expires_at || chosen < new Date(token.expires_at)));

  function openChange(next: boolean) {
    setOpen(next);
    if (next) {
      setDays(undefined);
      setDay("");
    }
  }

  async function save() {
    if (!lifetimeOk(days, day)) return;
    setSaving(true);
    try {
      const res = await fetch(`/api/mcp/tokens/${token.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(lifetimeBody(days, day)),
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok) {
        toast({ title: data.expires_at ? `“${token.name}” now works until ${formatDate(data.expires_at)}` : `“${token.name}” now never expires` });
        setOpen(false);
        onSaved();
      } else {
        toast({ title: data.error || "Failed to change the expiry", variant: "destructive" });
      }
    } catch {
      toast({ title: "Failed to change the expiry", variant: "destructive" });
    } finally {
      setSaving(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={openChange}>
      <DialogTrigger asChild>
        <Button size="sm" variant="ghost" className="h-8 gap-1.5 px-2 text-xs text-muted-foreground" title={label} aria-label={label}>
          <CalendarClock className="h-3.5 w-3.5" />
          Expiry
        </Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Change when it expires</DialogTitle>
          <DialogDescription>
            {token.status === "expired"
              ? `“${token.name}” expired on ${formatDate(token.expires_at)}. A new date makes it work again with the secret it has now.`
              : `Now ${expiryText(token)}. The new date counts from today.`}
          </DialogDescription>
        </DialogHeader>
        <LifetimePicker days={days} day={day} onDays={setDays} onDay={setDay} />
        {shortens && (
          <p className="text-xs text-amber-600 dark:text-amber-400">
            This makes it expire sooner: {token.expires_at ? `it now runs until ${formatDate(token.expires_at)}` : "it never expires now"}.
          </p>
        )}
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>Cancel</Button>
          <Button onClick={save} disabled={saving || !lifetimeOk(days, day)}>
            {saving && <Loader2 className="h-3.5 w-3.5 animate-spin mr-1.5" />}
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function RevokeButton({ token, busy, onRevoke }: Readonly<{ token: McpToken; busy: boolean; onRevoke: () => void }>) {
  const whose = token.is_mine ? "your" : `${ownerName(token)}'s`;
  const label = `Revoke ${whose} token “${token.name}”`;
  return (
    <AlertDialog>
      <AlertDialogTrigger asChild>
        <Button
          size="sm"
          variant="ghost"
          className="h-8 gap-1.5 px-2 text-xs text-muted-foreground hover:text-red-600"
          title={label}
          aria-label={label}
          disabled={busy}
        >
          {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Trash2 className="h-3.5 w-3.5" />}
          Revoke
        </Button>
      </AlertDialogTrigger>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Revoke this token?</AlertDialogTitle>
          <AlertDialogDescription>
            Every MCP client using {whose} token “{token.name}” loses access to Aurora at once. This can&apos;t be undone.
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction onClick={onRevoke} className="bg-destructive text-destructive-foreground hover:bg-destructive/90">
            Revoke
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

// Who besides its owner holds the secret: an admin who made or rotated it for them.
function issuedLine(t: McpToken) {
  if (!t.issued) return null;
  if (t.issued_by_me) return "Issued by you";
  const by = t.issued_by ?? "an admin no longer in this organization";
  return t.is_mine ? `Issued to you by ${by}, who also has its secret` : `Issued by ${by}`;
}

// Why a paused token does not work, for the person looking at it.
function pausedReason(t: McpToken) {
  if (t.owner_role === "admin") {
    return t.is_mine
      ? "Paused: you are an admin now, and someone else has this token's secret. Rotate it to get a secret only you know."
      : `Paused: ${ownerName(t)} is now an admin, and someone else has this token's secret. They can rotate it.`;
  }
  if (t.is_mine) {
    const by = t.issued_by ? `${t.issued_by}, who made this token for you,` : "the admin who made this token for you";
    return `Paused: ${by} is no longer an admin here. Rotate it to get a secret only you know.`;
  }
  const by = t.issued_by ? `${t.issued_by}, who has its secret,` : "the admin who has its secret";
  return `Paused: ${by} is no longer an admin here. Rotate it to issue a new secret.`;
}

const STATUS_STYLES: Record<string, string> = {
  active: "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400",
  paused: "bg-amber-500/10 text-amber-600 dark:text-amber-400",
  expired: "bg-muted text-muted-foreground",
  revoked: "bg-red-500/10 text-red-600 dark:text-red-400",
};


function ownerLine(t: McpToken) {
  if (!t.owner_email) return "Owner no longer in this organization";
  const name = t.owner_name ? `${t.owner_name} · ` : "";
  const you = t.is_mine ? " (you)" : "";
  return name + t.owner_email + you;
}

export default function McpTokens({ isAdmin = false, members = [], currentUserId = "" }: Readonly<{
  isAdmin?: boolean;
  members?: OrgMember[];
  currentUserId?: string;
}>) {
  const [tokens, setTokens] = useState<McpToken[]>([]);
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [newTokenName, setNewTokenName] = useState("");
  const [newTokenAccess, setNewTokenAccess] = useState<Access>("full");
  const [newTokenNote, setNewTokenNote] = useState("");
  const [newTokenLifetime, setNewTokenLifetime] = useState<Lifetime>(DEFAULT_LIFETIME);
  const [newTokenDay, setNewTokenDay] = useState("");
  const [newTokenFor, setNewTokenFor] = useState("");  // "" is the admin making it
  const [showOrg, setShowOrg] = useState(false);
  const [createdToken, setCreatedToken] = useState<string | null>(null);
  const [createdExpires, setCreatedExpires] = useState<string | null>(null);
  const [createdFor, setCreatedFor] = useState<OrgMember | null>(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [revoking, setRevoking] = useState<number | null>(null);
  const [rotating, setRotating] = useState<number | null>(null);
  // A new secret, shown once; owner is set when it is someone else's token.
  const [rotated, setRotated] = useState<{ token: string; name: string; expires_at: string | null; owner: string | null } | null>(null);

  const [loadError, setLoadError] = useState(false);
  // Only the latest request may fill the list, so a slow answer for the
  // other scope cannot replace the one on screen.
  const latestRequest = useRef(0);

  const fetchTokens = useCallback(async () => {
    const request = ++latestRequest.current;
    let loaded: McpToken[] | null = null;
    try {
      const res = await fetch(showOrg ? "/api/mcp/tokens?scope=org" : "/api/mcp/tokens");
      if (res.ok) loaded = (await res.json()).tokens || [];
    } catch {
      // reported below
    }
    if (request !== latestRequest.current) return;
    setTokens(loaded ?? []);
    setLoadError(loaded === null);
    setLoading(false);
  }, [showOrg]);

  useEffect(() => { fetchTokens(); }, [fetchTokens]);

  function selectScope(org: boolean) {
    if (org === showOrg) return;
    // Rows from the other scope are dropped before the new ones arrive.
    setTokens([]);
    setLoadError(false);
    setLoading(true);
    setShowOrg(org);
  }

  // Another admin makes their own token, so only members who are not admins are offered.
  const forOptions = members.filter((m) => m.id !== currentUserId && m.role !== "admin");
  const forMember = forOptions.find((m) => m.id === newTokenFor) ?? null;
  const canCreate = Boolean(newTokenName.trim() && newTokenNote.trim() && lifetimeOk(newTokenLifetime, newTokenDay));

  async function createToken() {
    if (!canCreate) return;
    setCreating(true);
    try {
      const res = await fetch("/api/mcp/tokens", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: newTokenName.trim(),
          access: newTokenAccess,
          note: newTokenNote.trim(),
          ...lifetimeBody(newTokenLifetime, newTokenDay),
          ...(forMember ? { for_user_id: forMember.id } : {}),
        }),
      });
      const data = await res.json();
      if (res.ok && data.token) {
        setCreatedToken(data.token);
        setCreatedExpires(data.expires_at ?? null);
        setCreatedFor(forMember);
        // A token made for someone else is theirs: it shows under Everyone, not Mine.
        if (forMember && !showOrg) selectScope(true);
        else fetchTokens();
      } else {
        toast({ title: data.error || "Failed to create token", variant: "destructive" });
      }
    } catch {
      toast({ title: "Failed to create token", variant: "destructive" });
    } finally {
      setCreating(false);
    }
  }

  async function revokeToken(t: McpToken) {
    setRevoking(t.id);
    try {
      const res = await fetch(`/api/mcp/tokens/${t.id}${t.is_mine ? "" : "?scope=org"}`, { method: "DELETE" });
      if (res.ok) {
        toast({ title: `Revoked “${t.name}”` });
        fetchTokens();
      } else {
        toast({ title: "Failed to revoke token", variant: "destructive" });
      }
    } catch {
      toast({ title: "Failed to revoke token", variant: "destructive" });
    } finally {
      setRevoking(null);
    }
  }

  async function rotateToken(t: McpToken) {
    setRotating(t.id);
    try {
      const res = await fetch(`/api/mcp/tokens/${t.id}${t.is_mine ? "" : "?scope=org"}`, { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (res.ok && data.token) {
        setRotated({ token: data.token, name: t.name, expires_at: data.expires_at ?? null, owner: t.is_mine ? null : ownerName(t) });
        fetchTokens();
      } else {
        toast({ title: data.error || "Failed to rotate token", variant: "destructive" });
      }
    } catch {
      toast({ title: "Failed to rotate token", variant: "destructive" });
    } finally {
      setRotating(null);
    }
  }

  function handleDialogClose(open: boolean) {
    setDialogOpen(open);
    if (!open) {
      setNewTokenName("");
      setNewTokenAccess("full");
      setNewTokenNote("");
      setNewTokenLifetime(DEFAULT_LIFETIME);
      setNewTokenDay("");
      setNewTokenFor("");
      setCreatedToken(null);
      setCreatedExpires(null);
      setCreatedFor(null);
    }
  }

  // The new secret goes to whoever rotates it: an admin's own token or a
  // member's, never another admin's. An expired token is extended, not rotated.
  function canRotate(t: McpToken) {
    if (t.status !== "active" && t.status !== "paused") return false;
    return t.is_mine || (isAdmin && t.owner_role !== "admin");
  }

  function renderTokens() {
    if (loading) {
      return (
        <div className="flex items-center justify-center py-12 text-muted-foreground gap-2">
          <Loader2 className="h-4 w-4 animate-spin" />
          Loading tokens...
        </div>
      );
    }
    if (loadError) {
      return (
        <div className="flex flex-col items-center justify-center py-12 text-muted-foreground">
          <p className="text-sm">{showOrg ? "Could not load this organization's tokens" : "Could not load your tokens"}</p>
          <Button variant="outline" size="sm" className="mt-3" onClick={fetchTokens}>Try again</Button>
        </div>
      );
    }
    if (tokens.length === 0) {
      return (
        <div className="flex flex-col items-center justify-center py-12 text-muted-foreground">
          <Key className="h-8 w-8 mb-2 opacity-40" />
          <p className="text-sm">{showOrg ? "No API tokens in this organization yet" : "No API tokens yet"}</p>
          <p className="text-xs mt-1">
            {isAdmin ? "Generate a token to connect MCP clients to Aurora" : "Only admins can generate tokens"}
          </p>
        </div>
      );
    }
    return (
    <div className="border rounded-lg divide-y">
      {tokens.map((t) => (
        <div key={t.id} className="flex items-center justify-between px-4 py-3 text-sm">
          <div className="flex flex-col gap-0.5 min-w-0">
            <div className="flex items-center gap-2">
              <span className="font-medium truncate">{t.name}</span>
              <span
                className={`text-[10px] px-1.5 py-0.5 rounded-full font-medium ${STATUS_STYLES[t.status] ?? STATUS_STYLES.revoked}`}
              >
                {t.status}
              </span>
              <span className="text-[10px] px-1.5 py-0.5 rounded-full font-medium bg-muted text-muted-foreground">
                {t.access === "read_only" ? "Read-only" : `Acts as ${t.owner_role ?? "owner"}`}
              </span>
            </div>
            {t.note && (
              <div className="text-xs text-muted-foreground line-clamp-2 break-words" title={t.note}>
                {t.note}
              </div>
            )}
            {showOrg && (
              <div className="text-xs text-muted-foreground truncate">
                {ownerLine(t)}
              </div>
            )}
            <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs text-muted-foreground [&>span]:whitespace-nowrap">
              <span className="font-mono">{t.token_preview}</span>
              <span>Created {formatDate(t.created_at)}</span>
              {issuedLine(t) && <span>{issuedLine(t)}</span>}
              {t.last_used_at && <span>Last used {formatDate(t.last_used_at)}</span>}
              {t.status === "expired" && <span>Expired {formatDate(t.expires_at)}</span>}
              {(t.status === "active" || t.status === "paused") && (
                <span>{t.expires_at ? `Expires ${formatDate(t.expires_at)}` : "Never expires"}</span>
              )}
            </div>
            {t.status === "paused" && <div className="text-xs text-amber-600 dark:text-amber-400">{pausedReason(t)}</div>}
            {t.status === "expired" && (
              <div className="text-xs text-muted-foreground">
                {isAdmin ? "Change its expiry to use it again, with the same secret." : "An admin can extend it to use it again."}
              </div>
            )}
          </div>
          {t.status !== "revoked" && (
            <div className="flex items-center shrink-0">
              {canRotate(t) && <RotateButton token={t} busy={rotating === t.id} onRotate={() => rotateToken(t)} />}
              {isAdmin && <ExpiryButton token={t} onSaved={fetchTokens} />}
              <RevokeButton token={t} busy={revoking === t.id} onRevoke={() => revokeToken(t)} />
            </div>
          )}
        </div>
      ))}
    </div>
    );
  }

  return (
    <div className="space-y-4 mr-4">
      <div className="flex items-center justify-between">
        <div>
          <h3 className="text-sm font-medium">MCP API Tokens</h3>
          <p className="text-xs text-muted-foreground mt-0.5">
            Generate tokens for MCP clients (Claude Desktop, Cursor, etc.) to access Aurora.
            A token acts as the person it is for: its creator, or the member an admin made it for.
            {!isAdmin && " Only admins can generate tokens; you can still rotate or revoke your own."}
            {" Lost a secret, or think it leaked? Rotate the token to get a new one."}
          </p>
        </div>
        <div className="flex items-center gap-2">
        {isAdmin && (
          <div className="flex rounded-md border text-xs overflow-hidden">
            {[{ org: false, label: "Mine" }, { org: true, label: "Everyone" }].map((o) => (
              <button
                key={o.label}
                type="button"
                onClick={() => selectScope(o.org)}
                aria-pressed={showOrg === o.org}
                className={`px-2.5 py-1.5 ${showOrg === o.org ? "bg-muted font-medium" : "text-muted-foreground hover:bg-muted/50"}`}
              >
                {o.label}
              </button>
            ))}
          </div>
        )}
        {isAdmin && (
        <Dialog open={dialogOpen} onOpenChange={handleDialogClose}>
          <DialogTrigger asChild>
            <Button size="sm" className="gap-1.5">
              <Plus className="h-3.5 w-3.5" />
              Generate Token
            </Button>
          </DialogTrigger>
          <DialogContent
            className="sm:max-w-2xl max-h-[90vh] overflow-y-auto"
            // The token is shown once: only Done or the close button dismiss it.
            onEscapeKeyDown={(e) => { if (createdToken) e.preventDefault(); }}
            onInteractOutside={(e) => { if (createdToken) e.preventDefault(); }}
          >
            {createdToken ? (
              <>
                <DialogHeader>
                  <DialogTitle>Token Created</DialogTitle>
                  <DialogDescription>
                    {createdFor
                      ? `This token acts as ${createdFor.name || createdFor.email}. Pass it to them securely: only this screen shows it. They see it in their own token list and can revoke it, and so can you.`
                      : "Copy the configuration below into your MCP client. The token will not be shown again."}
                    {createdExpires ? ` It stops working on ${formatDate(createdExpires)}.` : " It never expires."}
                  </DialogDescription>
                </DialogHeader>
                <SecretPanel token={createdToken} />
                <DialogFooter>
                  <Button onClick={() => handleDialogClose(false)}>Done</Button>
                </DialogFooter>
              </>
            ) : (
              <>
                <DialogHeader>
                  <DialogTitle>Generate MCP Token</DialogTitle>
                  <DialogDescription>
                    Create a token for an MCP client. Its secret is shown once.
                  </DialogDescription>
                </DialogHeader>
                <div className="space-y-1.5">
                  <Label htmlFor="mcp-token-name">Name</Label>
                  <Input
                    id="mcp-token-name"
                    placeholder="e.g. My Cursor IDE"
                    value={newTokenName}
                    onChange={(e) => setNewTokenName(e.target.value)}
                    autoFocus
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="mcp-token-note">What it is for</Label>
                  <Textarea
                    id="mcp-token-note"
                    placeholder="e.g. Cursor on my work laptop, to look up incidents while on call"
                    value={newTokenNote}
                    onChange={(e) => setNewTokenNote(e.target.value)}
                    maxLength={NOTE_MAX}
                    rows={2}
                    required
                  />
                </div>
                {forOptions.length > 0 && (
                  <div className="space-y-1.5">
                    <Label htmlFor="mcp-token-for">Who it is for</Label>
                    <select
                      id="mcp-token-for"
                      value={newTokenFor}
                      onChange={(e) => setNewTokenFor(e.target.value)}
                      className="flex h-9 w-full rounded-md border border-input bg-transparent px-3 py-1 text-sm shadow-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring"
                    >
                      <option value="">You</option>
                      {forOptions.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.name ? `${m.name} · ${m.email}` : m.email} ({m.role})
                        </option>
                      ))}
                    </select>
                    <p className="text-xs text-muted-foreground">
                      {forMember
                        ? "Acts as them, with their integrations. Listed under their name, marked as made by you."
                        : "Acts as you. To give a member access, pick them here."}
                    </p>
                  </div>
                )}
                <LifetimePicker
                  days={newTokenLifetime}
                  day={newTokenDay}
                  onDays={setNewTokenLifetime}
                  onDay={setNewTokenDay}
                />
                <div className="space-y-1.5">
                  <div className="text-sm font-medium">Access</div>
                  <div className="grid gap-2 sm:grid-cols-2">
                    {accessOptions(forMember).map((o) => (
                      <button
                        key={o.value}
                        type="button"
                        onClick={() => setNewTokenAccess(o.value)}
                        aria-pressed={newTokenAccess === o.value}
                        className={`rounded-md border p-3 text-left ${newTokenAccess === o.value ? "border-foreground bg-muted" : "hover:bg-muted/50"}`}
                      >
                        <div className="text-sm font-medium">{o.label}</div>
                        <div className="text-xs text-muted-foreground mt-0.5">{o.hint}</div>
                      </button>
                    ))}
                  </div>
                </div>
                <DialogFooter>
                  <Button variant="outline" onClick={() => handleDialogClose(false)}>Cancel</Button>
                  <Button onClick={createToken} disabled={creating || !canCreate}>
                    {creating && <Loader2 className="h-3.5 w-3.5 animate-spin mr-1.5" />}
                    Generate
                  </Button>
                </DialogFooter>
              </>
            )}
          </DialogContent>
        </Dialog>
        )}
        </div>
      </div>

      {renderTokens()}

      <Dialog open={rotated !== null} onOpenChange={(open) => { if (!open) setRotated(null); }}>
        <DialogContent
          className="sm:max-w-2xl max-h-[90vh] overflow-y-auto"
          // Shown once, like a new token: only Done or the close button dismiss it.
          onEscapeKeyDown={(e) => e.preventDefault()}
          onInteractOutside={(e) => e.preventDefault()}
        >
          {rotated && (
            <>
              <DialogHeader>
                <DialogTitle>New secret for “{rotated.name}”</DialogTitle>
                <DialogDescription>
                  {rotated.owner
                    ? `This token acts as ${rotated.owner}. Their MCP clients stop working until the new secret replaces the old one: pass it to them securely, as only this screen shows it.`
                    : "Put it in your MCP clients in place of the old one, which no longer works. It will not be shown again."}
                  {rotated.expires_at ? ` It still stops working on ${formatDate(rotated.expires_at)}.` : " It never expires."}
                </DialogDescription>
              </DialogHeader>
              <SecretPanel token={rotated.token} />
              <DialogFooter>
                <Button onClick={() => setRotated(null)}>Done</Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}
