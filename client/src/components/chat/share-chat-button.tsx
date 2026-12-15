"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Check, Link2, Share2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/hooks/use-toast";

/** `path` is the link's path, or null when the chat isn't shared. */
interface Share { path: string | null; public: boolean }

/**
 * Share a chat by link: a read-only, redacted copy at /share/<org>/<token>.
 * Shown only to the chat's owner (the backend answers 404 to anyone else),
 * as a button with a popover, or in place with `panel`.
 */
export function ShareChatButton({ sessionId, panel }: {
  sessionId: string;
  /** Show the settings in place, inside this frame, instead of behind a button. */
  panel?: (content: ReactNode) => ReactNode;
}) {
  const { toast } = useToast();
  const [share, setShare] = useState<Share | null>(null);
  const [saving, setSaving] = useState(false);
  const [copied, setCopied] = useState(false);
  const url = `/api/chat-sessions/${encodeURIComponent(sessionId)}/share`;

  // Bumped on every chat switch: answers from an earlier one (even for the same
  // chat, after A -> B -> A) are dropped, so they can't bring back a revoked link.
  const generation = useRef(0);

  // Bumped by every read and every saved change: only the latest one is applied.
  const latest = useRef(0);
  const load = useCallback(() => {
    const gen = generation.current;
    const seq = ++latest.current;
    fetch(url).then(res => (res.ok ? res.json() : null))
      .then(data => { if (generation.current === gen && latest.current === seq) setShare(data); }).catch(() => {});
  }, [url]);
  // The chat currently shown, to re-read it if a change made on an earlier visit lands.
  const shownUrl = useRef(url);
  shownUrl.current = url;

  useEffect(() => {
    ++generation.current;
    setShare(null);
    setSaving(false);
    load();
  }, [load]);

  if (!share) return null;
  const link = share.path ? `${window.location.origin}${share.path}` : null;

  const toggle = async (shared: boolean) => {
    const gen = generation.current;
    setSaving(true);
    try {
      const res = await fetch(url, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ shared }) });
      if (!res.ok) throw new Error();
      const data = await res.json();
      if (generation.current === gen) { ++latest.current; setShare(data); }
      // Left and came back meanwhile: what's shown was read before this landed.
      else if (shownUrl.current === url) load();
    } catch {
      if (generation.current === gen) toast({ title: "Sharing not changed", description: "Try again.", variant: "destructive" });
    } finally {
      if (generation.current === gen) setSaving(false);
    }
  };

  const copy = async () => {
    if (!link) return;
    try {
      await navigator.clipboard.writeText(link);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      toast({ title: "Copy this link", description: link });
    }
  };

  const settings = (
    <div className="space-y-3">
      <div className="flex items-start justify-between gap-3">
        <div>
          <label htmlFor="share-chat-link" className="text-sm font-medium">Share by link</label>
          <p className="text-xs text-muted-foreground">
            {share.public
              ? "Anyone with the link can read this chat, including tool output."
              : "Signed-in members of your org with the link can read this chat."}{" "}
            Read-only; recognised secrets are redacted.
          </p>
        </div>
        <Switch id="share-chat-link" checked={Boolean(link)} disabled={saving} onCheckedChange={toggle} />
      </div>
      {link && (
        <Button variant="outline" size="sm" className="w-full gap-1.5" onClick={copy}>
          {copied ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : <Link2 className="h-3.5 w-3.5" aria-hidden="true" />}
          {copied ? "Link copied" : "Copy link"}
        </Button>
      )}
    </div>
  );
  if (panel) return <>{panel(settings)}</>;

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="sm" className="h-8 gap-1.5 text-muted-foreground">
          <Share2 className="h-3.5 w-3.5" aria-hidden="true" />
          {link ? "Shared" : "Share"}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80">{settings}</PopoverContent>
    </Popover>
  );
}
