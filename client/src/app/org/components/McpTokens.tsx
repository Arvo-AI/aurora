"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import { Plus, Trash2, Copy, Loader2, Key, Check } from "lucide-react";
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
  made_for_owner: boolean;  // an admin made it for its owner
  made_by: string | null;
  made_by_me: boolean;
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

function lifetimeHint(days: Lifetime, day: string) {
  if (days === null) return "Never expires: whoever holds it keeps access until someone revokes it.";
  if (days === "custom") return day ? `Stops working at the end of ${formatDate(endOfDay(day).toISOString())}.` : "Pick the last day it works.";
  return `Stops working on ${formatDate(new Date(Date.now() + days * 86_400_000).toISOString())}.`;
}

function RevokeButton({ token, busy, onRevoke }: Readonly<{ token: McpToken; busy: boolean; onRevoke: () => void }>) {
  const whose = token.is_mine ? "your" : `${token.owner_name || token.owner_email || "its owner"}'s`;
  const label = `Revoke ${whose} token “${token.name}”`;
  return (
    <AlertDialog>
      <AlertDialogTrigger asChild>
        <Button
          size="icon"
          variant="ghost"
          className="h-8 w-8 text-muted-foreground hover:text-red-600"
          title={label}
          aria-label={label}
          disabled={busy}
        >
          {busy ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Trash2 className="h-3.5 w-3.5" />}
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

function madeByLine(t: McpToken) {
  if (!t.made_for_owner) return null;
  if (t.made_by_me) return "Made by you";
  return `Made ${t.is_mine ? "for you " : ""}by ${t.made_by ?? "an admin no longer in this organization"}`;
}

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
  const [copiedToken, setCopiedToken] = useState(false);
  const [copiedConfig, setCopiedConfig] = useState(false);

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
  const today = localDay(new Date());
  const dayOk = newTokenLifetime !== "custom" || (newTokenDay >= today && endOfDay(newTokenDay) > new Date());
  const canCreate = Boolean(newTokenName.trim() && newTokenNote.trim() && dayOk);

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
          ...(newTokenLifetime === "custom"
            ? { expires_at: endOfDay(newTokenDay).toISOString() }
            : { expires_days: newTokenLifetime }),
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

  function copyToken() {
    if (createdToken) {
      navigator.clipboard.writeText(createdToken);
      setCopiedToken(true);
      setTimeout(() => setCopiedToken(false), 2000);
    }
  }

  function mcpConfigJson(token: string) {
    const backendUrl = (getEnv('NEXT_PUBLIC_BACKEND_URL') || 'http://localhost:5080').replace(/\/$/, '');
    const isLocal = /^https?:\/\/(localhost|127\.0\.0\.1)(:|$)/.test(backendUrl);
    const mcpUrl = isLocal ? backendUrl.replace(/:\d+/, ':8811') : `${backendUrl}/mcp`;
    return JSON.stringify({
      mcpServers: {
        aurora: {
          url: mcpUrl,
          headers: { Authorization: `Bearer ${token}` },
        },
      },
    }, null, 2);
  }

  function copyConfig(token: string) {
    navigator.clipboard.writeText(mcpConfigJson(token));
    setCopiedConfig(true);
    setTimeout(() => setCopiedConfig(false), 2000);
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
      setCopiedToken(false);
      setCopiedConfig(false);
    }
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
              <span className={`text-[10px] px-1.5 py-0.5 rounded-full font-medium ${
                t.status === "active"
                  ? "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
                  : "bg-red-500/10 text-red-600 dark:text-red-400"
              }`}>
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
            <div className="flex items-center gap-3 text-xs text-muted-foreground">
              <span className="font-mono">{t.token_preview}</span>
              <span>Created {formatDate(t.created_at)}</span>
              {madeByLine(t) && <span>{madeByLine(t)}</span>}
              {t.last_used_at && <span>Last used {formatDate(t.last_used_at)}</span>}
              {t.status === "active" && <span>{t.expires_at ? `Expires ${formatDate(t.expires_at)}` : "Never expires"}</span>}
            </div>
          </div>
          {t.status === "active" && (
            <RevokeButton token={t} busy={revoking === t.id} onRevoke={() => revokeToken(t)} />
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
            {!isAdmin && " Only admins can generate tokens; you can still revoke your own."}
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
                <div className="space-y-3">
                  <div className="flex gap-2 min-w-0">
                    <Input
                      readOnly
                      value={createdToken}
                      className="font-mono !text-[11px] min-w-0"
                    />
                    <Button size="icon" variant="outline" onClick={copyToken} title="Copy token">
                      {copiedToken ? <Check className="h-4 w-4 text-emerald-500" /> : <Copy className="h-4 w-4" />}
                    </Button>
                  </div>
                  <div className="relative">
                    <pre className="bg-muted rounded-md p-3 pr-10 text-xs font-mono overflow-x-auto whitespace-pre-wrap break-all max-h-48">{mcpConfigJson(createdToken)}</pre>
                    <Button
                      size="icon"
                      variant="ghost"
                      className="absolute top-1.5 right-1.5 h-7 w-7"
                      onClick={() => copyConfig(createdToken)}
                      title="Copy configuration"
                      aria-label="Copy configuration"
                    >
                      {copiedConfig ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
                    </Button>
                  </div>
                  <p className="text-xs text-muted-foreground">
                    Paste into <code className="text-[11px] bg-muted px-1 py-0.5 rounded">.cursor/mcp.json</code> (Cursor) or <code className="text-[11px] bg-muted px-1 py-0.5 rounded">claude_desktop_config.json</code> (Claude Desktop). Works with any MCP client.
                  </p>
                </div>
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
                <div className="space-y-1.5">
                  <div className="text-sm font-medium">Expires after</div>
                  <div className="flex rounded-md border text-xs overflow-hidden w-fit">
                    {LIFETIME_OPTIONS.map((o) => (
                      <button
                        key={o.label}
                        type="button"
                        onClick={() => setNewTokenLifetime(o.days)}
                        aria-pressed={newTokenLifetime === o.days}
                        className={`px-3 py-1.5 ${newTokenLifetime === o.days ? "bg-muted font-medium" : "text-muted-foreground hover:bg-muted/50"}`}
                      >
                        {o.label}
                      </button>
                    ))}
                  </div>
                  {newTokenLifetime === "custom" && (
                    <Input
                      type="date"
                      aria-label="Last day it works"
                      min={today}
                      value={newTokenDay}
                      onChange={(e) => setNewTokenDay(e.target.value)}
                      className="w-fit"
                    />
                  )}
                  <p className="text-xs text-muted-foreground">
                    {lifetimeHint(newTokenLifetime, newTokenDay)}
                  </p>
                </div>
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
    </div>
  );
}
