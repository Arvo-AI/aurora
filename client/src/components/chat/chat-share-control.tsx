"use client";

import { useEffect, useRef, useState } from "react";
import { Check, Link2, Share2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/hooks/use-toast";

export type ChatVisibility = "private" | "org";

/** Fired on window after any control changes a chat's visibility, so the
 * chat header and the history sidebar stay in step. */
export const CHAT_VISIBILITY_EVENT = "chatVisibilityChanged";
export type ChatVisibilityEventDetail = { sessionId: string; visibility: ChatVisibility };

export function announceChatVisibility(sessionId: string, visibility: ChatVisibility) {
  window.dispatchEvent(
    new CustomEvent<ChatVisibilityEventDetail>(CHAT_VISIBILITY_EVENT, { detail: { sessionId, visibility } }),
  );
}

interface ChatShareControlProps {
  sessionId: string;
  visibility: ChatVisibility;
  /** The owner or an admin may change who sees the chat; anyone else only copies the link. */
  canShare: boolean;
  onVisibilityChange: (sessionId: string, visibility: ChatVisibility) => void;
}

/**
 * Share a chat with the rest of the org. The link is the chat's own URL: it
 * only opens for signed-in members of the same org, and only once the chat is
 * shared (or for people who could already read it). Never public.
 */
export function ChatShareControl({ sessionId, visibility, canShare, onVisibilityChange }: ChatShareControlProps) {
  const { toast } = useToast();
  const [saving, setSaving] = useState(false);
  const [copied, setCopied] = useState(false);
  const shared = visibility === "org";
  // A completion only counts if this control is still mounted and the request
  // is the latest one it made. Leaving the chat unmounts the control, so a
  // late answer from an earlier visit (A -> B -> A) can't overwrite a newer one.
  const mountedRef = useRef(true);
  const requestRef = useRef(0);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const setShared = async (on: boolean) => {
    const next: ChatVisibility = on ? "org" : "private";
    const requestId = ++requestRef.current;
    const isCurrent = () => mountedRef.current && requestRef.current === requestId;
    setSaving(true);
    try {
      const res = await fetch(`/api/chat-sessions/${encodeURIComponent(sessionId)}/visibility`, {
        method: "PUT",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ visibility: next }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        throw new Error(data?.error || "Couldn't change who can see this chat.");
      }
      if (isCurrent()) {
        onVisibilityChange(sessionId, next);
        announceChatVisibility(sessionId, next);
      }
    } catch (err) {
      toast({
        title: "Sharing not changed",
        description: err instanceof Error ? err.message : "Try again.",
        variant: "destructive",
      });
    } finally {
      setSaving(false);
    }
  };

  const copyLink = async () => {
    const url = `${window.location.origin}/chat?sessionId=${encodeURIComponent(sessionId)}`;
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      toast({ title: "Couldn't copy the link", description: url });
    }
  };

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="sm" className="h-8 gap-1.5 text-muted-foreground">
          <Share2 className="h-3.5 w-3.5" aria-hidden="true" />
          {shared ? "Shared" : "Share"}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80 space-y-3">
        <div className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <label htmlFor="chat-share-org" className="text-sm font-medium">
              Visible to everyone in your org
            </label>
            <p className="text-xs text-muted-foreground">
              Members can open this chat read-only. Only its owner can keep sending messages.
            </p>
          </div>
          <Switch
            id="chat-share-org"
            checked={shared}
            disabled={!canShare || saving}
            onCheckedChange={setShared}
          />
        </div>
        {!canShare && (
          <p className="text-xs text-muted-foreground">Only the chat&apos;s owner or an admin can change this.</p>
        )}
        <Button variant="outline" size="sm" className="w-full gap-1.5" onClick={copyLink}>
          {copied ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : <Link2 className="h-3.5 w-3.5" aria-hidden="true" />}
          {copied ? "Link copied" : "Copy link"}
        </Button>
        <p className="text-xs text-muted-foreground">
          {shared
            ? "The link opens for signed-in members of your org. It is never public."
            : "While private, the link opens only for you and people who can already read every chat."}
        </p>
      </PopoverContent>
    </Popover>
  );
}
