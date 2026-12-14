"use client";

import { useEffect, useRef, useState } from "react";
import { Building2, Check, Link2, Lock, Share2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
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

/** Sharing state and actions. Lives in the component that stays mounted, so a
 * popover closing mid-request doesn't drop the answer. */
function useChatShare({ sessionId, onVisibilityChange }: ChatShareControlProps) {
  const { toast } = useToast();
  const [saving, setSaving] = useState(false);
  const [copied, setCopied] = useState(false);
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

  return { saving, copied, setShared, copyLink };
}

type ShareState = ReturnType<typeof useChatShare>;

/**
 * The sharing settings, laid out like an artifact's share dialog: who can
 * access the chat, then the link. The link only opens for signed-in members
 * of the same org, and only once the chat is shared (or for people who could
 * already read it). Never public.
 */
function ShareSettings({ visibility, canShare, share }: { visibility: ChatVisibility; canShare: boolean; share: ShareState }) {
  const shared = visibility === "org";
  return (
    <div className="space-y-3">
      <div className="space-y-1.5">
        <p className="text-xs font-medium text-muted-foreground">Who can access</p>
        <Select
          value={visibility}
          disabled={!canShare || share.saving}
          onValueChange={(v) => share.setShared(v === "org")}
        >
          <SelectTrigger className="h-9" aria-label="Who can access this chat">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="private">
              <span className="flex items-center gap-2"><Lock className="h-3.5 w-3.5" aria-hidden="true" />Private</span>
            </SelectItem>
            <SelectItem value="org">
              <span className="flex items-center gap-2"><Building2 className="h-3.5 w-3.5" aria-hidden="true" />Everyone in your org</span>
            </SelectItem>
          </SelectContent>
        </Select>
        <p className="text-xs text-muted-foreground">
          {shared
            ? "Org members with the link can read it. Only the owner can keep sending messages."
            : "The link gives no one in the org extra access. It opens only for people who could already read the chat: its owner, chat auditors, and readers of its incident or action."}
        </p>
        {!canShare && (
          <p className="text-xs text-muted-foreground">Only the chat&apos;s owner or an admin can change this.</p>
        )}
      </div>
      <Button variant="outline" size="sm" className="w-full gap-1.5" onClick={share.copyLink}>
        {share.copied ? <Check className="h-3.5 w-3.5" aria-hidden="true" /> : <Link2 className="h-3.5 w-3.5" aria-hidden="true" />}
        {share.copied ? "Link copied" : "Copy link"}
      </Button>
      <p className="text-[11px] text-muted-foreground">The link only opens for people signed in to your org. It is never public.</p>
    </div>
  );
}

/** A Share button that opens the settings in a popover (chat header, History rows). */
export function ChatShareControl(props: ChatShareControlProps) {
  const share = useChatShare(props);
  const shared = props.visibility === "org";
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="sm" className="h-8 gap-1.5 text-muted-foreground">
          <Share2 className="h-3.5 w-3.5" aria-hidden="true" />
          {shared ? "Shared" : "Share"}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-80">
        <ShareSettings visibility={props.visibility} canShare={props.canShare} share={share} />
      </PopoverContent>
    </Popover>
  );
}

/** The same settings shown in place, for a page's side panel. */
export function ChatShareSettings(props: ChatShareControlProps) {
  const share = useChatShare(props);
  return <ShareSettings visibility={props.visibility} canShare={props.canShare} share={share} />;
}
