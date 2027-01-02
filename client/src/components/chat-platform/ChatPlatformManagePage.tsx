"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import { useRouter } from "next/navigation";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Checkbox } from "@/components/ui/checkbox";
import { ArrowLeft, AlertCircle, Loader2, LogOut, Bell, RefreshCw, X, Pencil, ChevronDown, ChevronRight, Search, Plus, ChevronsUpDown, Check, Users } from "lucide-react";
import { useToast } from "@/hooks/use-toast";
import { useUser } from "@/hooks/useAuthHooks";
import { canWrite as checkCanWrite, isAdmin as checkIsAdmin } from "@/lib/roles";
import { useCanEditMemory } from "@/hooks/useCanEditMemory";
import { useAutoMonitorsEnabled } from "@/hooks/useDetectionEnabled";
import { DisconnectConfirmDialog } from "@/components/ui/disconnect-confirm-dialog";
import { queryClient, jsonFetcher } from "@/lib/query";
import { apiErrorMessage } from "@/lib/services/api-client";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type {
  ChatPlatformChannel,
  ChatPlatformManageConfig,
  ChatPlatformStatus,
  NotificationPreferenceKey,
} from "@/lib/chat-platform/manage-config";
import { TEAMS_APP_DOWNLOAD_URL, TEAMS_CUSTOMER_SETUP, TEAMS_SETUP_DOCS_URL } from "@/lib/chat-platform/teams-setup";
import { TeamsSetupIncompleteBanner } from "@/components/chat-platform/TeamsSetupIncompleteBanner";
import type { TeamsStatus } from "@/lib/services/teams";

type PreferenceKey = NotificationPreferenceKey;

// Each card group is backed by a start + end boolean preference. The UI
// exposes a single "when to notify" dropdown per group and derives/writes the
// two underlying booleans, so the backend dispatcher gates stay unchanged.
type NotifyMode = "never" | "start" | "end" | "both";

const NOTIFY_MODE_LABELS: Record<NotifyMode, string> = {
  never: "Never",
  start: "On start",
  end: "On end",
  both: "On start and end",
};

function modeFromBooleans(start: boolean, end: boolean): NotifyMode {
  if (start && end) return "both";
  if (start) return "start";
  if (end) return "end";
  return "never";
}

function booleansFromMode(mode: NotifyMode): { start: boolean; end: boolean } {
  return { start: mode === "start" || mode === "both", end: mode === "end" || mode === "both" };
}

function storedBoolean(val: unknown, fallback: boolean): boolean {
  if (val === null || val === undefined) return fallback;
  if (typeof val === "boolean") return val;
  return val === "true";
}

function booleansFromPrefs(
  defaults: Record<string, boolean>,
  stored: Record<string, unknown> | undefined,
): Record<string, boolean> {
  const loaded: Record<string, boolean> = {};
  for (const [key, defaultValue] of Object.entries(defaults)) {
    loaded[key] = storedBoolean(stored?.[key], defaultValue);
  }
  return loaded;
}

export function ChatPlatformManagePage({ config }: { config: ChatPlatformManageConfig }) {
  const router = useRouter();
  const { toast } = useToast();
  const { user } = useUser();
  const canWrite = checkCanWrite(user?.role);
  const admin = checkIsAdmin(user?.role);
  const canEditMemory = useCanEditMemory() === true;
  const ChannelIcon = config.channelIcon;
  const MemoryCard = config.MemoryCard;
  const notificationGroups = config.notificationGroups;

  const [platformStatus, setPlatformStatus] = useState<ChatPlatformStatus | null>(null);
  const [isLoadingStatus, setIsLoadingStatus] = useState(true);
  const [statusLoadError, setStatusLoadError] = useState<string | null>(null);
  const [isDisconnecting, setIsDisconnecting] = useState(false);
  const [showDisconnectDialog, setShowDisconnectDialog] = useState(false);

  const autoMonitorsEnabled = useAutoMonitorsEnabled();
  const [preferences, setPreferences] = useState<Record<PreferenceKey, boolean>>(
    () => ({ ...config.defaultPreferences }),
  );
  const [allowUnregistered, setAllowUnregistered] = useState(
    config.guestAccess?.defaultEnabled ?? true,
  );
  // False until a successful read. A failed load must not look like the default.
  const [guestPrefReady, setGuestPrefReady] = useState(false);
  const [guestPrefError, setGuestPrefError] = useState<string | null>(null);
  const [savingGuest, setSavingGuest] = useState(false);
  const [isLoadingPrefs, setIsLoadingPrefs] = useState(true);
  // False until a read succeeded: a switch must not show a default as the saved setting.
  const [prefsLoaded, setPrefsLoaded] = useState(false);
  const [savingPrefs, setSavingPrefs] = useState<Record<string, boolean>>({});

  const [connectedChannels, setConnectedChannels] = useState<ChatPlatformChannel[]>([]);
  const [dismissedChannels, setDismissedChannels] = useState<ChatPlatformChannel[]>([]);
  // The single channel that receives the structured incident card.
  const [cardChannelId, setCardChannelId] = useState<string | null>(null);
  const [isSettingCard, setIsSettingCard] = useState(false);
  // Searchable card-channel picker (Popover open state + its filter query).
  const [cardPickerOpen, setCardPickerOpen] = useState(false);
  const [cardPickerQuery, setCardPickerQuery] = useState("");
  const [isLoadingChannels, setIsLoadingChannels] = useState(true);
  // channel_id currently being edited inline (description pen), plus its draft
  const [editingChannelId, setEditingChannelId] = useState<string | null>(null);
  const [editingDraft, setEditingDraft] = useState("");
  // Search box over the active channel list (mirrors the activate panel search).
  const [activeQuery, setActiveQuery] = useState("");
  // "Activate more channels" panel: search query, checked ids, in-flight flag.
  // Open by default so the aware-but-inactive channels are discoverable.
  const [showActivate, setShowActivate] = useState(true);
  const [activateQuery, setActivateQuery] = useState("");
  const [activateSelected, setActivateSelected] = useState<Set<string>>(new Set());
  const [isActivating, setIsActivating] = useState(false);

  const loadChannels = useCallback(async () => {
    try {
      const data = await config.service.getChannels();
      setConnectedChannels(data.connected);
      setDismissedChannels(data.dismissed);
      setCardChannelId(data.card_channel_id ?? null);
      // The OAuth callback can redirect while descriptions are still generating.
      // If the initial load shows any pending/generating rows, start polling so
      // the spinner resolves without needing a manual refresh.
      if (data.connected.some((c) => c.metadata_status === "generating" || c.metadata_status === "pending")) {
        pollChannelsUntilSettled();
      }
    } catch (error) {
      console.error("Error loading Slack channels:", error);
    } finally {
      setIsLoadingChannels(false);
    }
  }, []);

  // Description generation runs async on the worker, so poll the channel list
  // until nothing is still 'generating'/'pending' (capped so we never poll
  // forever — the cap is on consecutive no-change ticks, not total time).
  // Cleared on unmount.
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Each polling chain gets a generation token. Starting a new chain (or
  // unmounting) bumps the token, so a callback from a superseded chain — e.g. a
  // loadChannels poll still in flight when handleActivateSelected starts one
  // with awaitingIds — bails out instead of clobbering the newer chain or
  // firing setState after unmount.
  const pollGenRef = useRef(0);
  useEffect(() => () => {
    pollGenRef.current += 1; // invalidate any in-flight poll on unmount
    if (pollTimerRef.current) clearTimeout(pollTimerRef.current);
  }, []);

  const pollChannelsUntilSettled = useCallback((
    attempt = 0,
    keepGoingWhileEmpty = false,
    awaitingIds: string[] = [],
    gen?: number,
    lastProgress = -1,
  ) => {
    // First call in a chain claims a fresh generation; recursive calls carry it.
    const myGen = gen ?? ++pollGenRef.current;
    if (pollTimerRef.current) clearTimeout(pollTimerRef.current);
    // ~30s ceiling (15 tries × 2s), but the counter resets on every observed
    // change (see `progress` below), so this bounds how long we wait on a STALLED
    // job, not total runtime. A bulk activation joins ~40 channels/min for many
    // minutes; a fixed budget would stop updating the list after 30s and leave
    // the rest visible only on a manual refresh. Every tick is a ?live=0 read
    // (DB only, ~15ms), so a long poll never touches Slack's rate limits.
    if (attempt >= 15) return;
    pollTimerRef.current = setTimeout(async () => {
      try {
        // Poll mode: DB-only read (no Slack). We're only watching metadata_status
        // settle as the worker describes channels, so this must not fire the
        // rate-limited workspace re-list on every 2s tick. It also means the
        // response's `dismissed` (available-to-join) list is empty by design, so
        // we deliberately do NOT refetch dismissedChannels here.
        const data = await config.service.getChannels(true);
        // This chain was superseded (or the component unmounted) while awaiting —
        // drop the result so we don't stomp newer state or reschedule.
        if (myGen !== pollGenRef.current) return;
        setConnectedChannels(data.connected);
        setCardChannelId(data.card_channel_id ?? null);
        // A channel that just became active (e.g. bulk-activate joined it) must
        // drop out of the Inactive list, otherwise it shows in both places and
        // can be "activated" again. Poll mode doesn't refetch `dismissed`, so
        // prune it locally against the fresh connected set.
        const connectedIds = new Set(data.connected.map((c) => c.channel_id));
        setDismissedChannels((prev) => prev.filter((c) => !connectedIds.has(c.channel_id)));

        const stillWorking = data.connected.some(
          (c) => c.metadata_status === "generating" || c.metadata_status === "pending",
        );
        // keepGoingWhileEmpty: right after connect the background registration
        // task may not have inserted any rows yet, so an empty list isn't "done"
        // — keep polling until rows appear (then normal settle logic takes over).
        const waitingForFirstRows = keepGoingWhileEmpty && data.connected.length === 0;
        // Bulk-activate returns BEFORE the worker inserts the joined rows, so an
        // absence of pending rows isn't "done" yet — keep polling until every
        // submitted id has actually shown up in the connected list.
        const waitingForQueuedIds = awaitingIds.some((id) => !connectedIds.has(id));
        // Anything still happening? Counts rows arriving (a join landed) AND
        // descriptions finishing, so either kind of progress keeps the poll alive.
        // Monotonic, so it can't be gamed by a row disappearing.
        const described = data.connected.filter(
          (c) => c.metadata_status !== "generating" && c.metadata_status !== "pending",
        ).length;
        const progress = Math.max(data.connected.length + described, lastProgress);
        // Made progress this tick — reset the stall budget. Otherwise count down.
        const nextAttempt = progress > lastProgress ? 0 : attempt + 1;
        if (stillWorking || waitingForFirstRows || waitingForQueuedIds) {
          pollChannelsUntilSettled(nextAttempt, keepGoingWhileEmpty, awaitingIds, myGen, progress);
        }
      } catch (error) {
        console.error("Error polling Slack channels:", error);
      }
    }, 2000);
  }, []);

  const loadStatus = useCallback(async () => {
    setStatusLoadError(null);
    try {
      const status = await config.service.getStatus();
      setPlatformStatus(status);
    } catch (error: unknown) {
      setPlatformStatus({ connected: false });
      setStatusLoadError(apiErrorMessage(error, `Failed to load ${config.displayName} status`));
    } finally {
      setIsLoadingStatus(false);
    }
  }, [config.displayName, config.service]);

  const loadPreferences = useCallback(async () => {
    try {
      const defaults = config.defaultPreferences;
      const keys = Object.keys(defaults);
      if (config.guestAccess) keys.push(config.guestAccess.preferenceKey);
      const params = new URLSearchParams();
      keys.forEach((k) => params.append("keys", k));

      const response = await fetch(`/api/proxy/user-preferences/batch?${params.toString()}`);
      // A failed read must not present the default as the saved setting.
      if (!response.ok) {
        setGuestPrefError("Couldn't load who can message Aurora.");
        return;
      }
      const data = await response.json();
      const stored = data.preferences as Record<string, unknown> | undefined;
      setPreferences((prev) => ({ ...prev, ...booleansFromPrefs(defaults, stored) }));
      setPrefsLoaded(true);
      if (config.guestAccess) {
        // Never saved: keep the same default the backend uses.
        setAllowUnregistered(storedBoolean(
          stored?.[config.guestAccess.preferenceKey],
          config.guestAccess.defaultEnabled,
        ));
        setGuestPrefReady(true);
        setGuestPrefError(null);
      }
    } catch (error) {
      setGuestPrefError("Couldn't load who can message Aurora.");
      console.error(`Error loading ${config.displayName} notification preferences:`, error);
    } finally {
      setIsLoadingPrefs(false);
    }
  }, [config]);

  useEffect(() => {
    loadStatus();
  }, [loadStatus]);

  // The Slack callback sends a failed or expired connection back here.
  useEffect(() => {
    const url = new URL(globalThis.window.location.href);
    if (url.searchParams.get("slack_auth") !== "failed") return;
    toast({
      title: "Slack was not connected",
      description: "The connection failed or expired. Please connect again.",
      variant: "destructive",
    });
    url.searchParams.delete("slack_auth");
    url.searchParams.delete("error");
    globalThis.window.history.replaceState(null, "", url);
  }, [toast]);

  useEffect(() => {
    if (!platformStatus?.connected) {
      setIsLoadingPrefs(false);
      setIsLoadingChannels(false);
      return;
    }
    loadPreferences();
    loadChannels();
    // Just connected: channel auto-registration runs on the worker now, so the
    // table may be empty for a moment. Poll so rows + descriptions appear
    // without a manual refresh.
    const authParam = config.id === "slack" ? "slack_auth" : "teams_auth";
    if (globalThis.window !== undefined &&
        new URLSearchParams(globalThis.window.location.search).get(authParam) === "success") {
      pollChannelsUntilSettled(0, true);
    }
  }, [platformStatus?.connected, config.id, loadPreferences, loadChannels, pollChannelsUntilSettled]);

  const handleDismissChannel = async (channelId: string) => {
    const isCard = channelId === cardChannelId;
    // Deactivating the card channel is allowed, but warn: the card then has no
    // destination until the user picks a new one.
    if (isCard && globalThis.window !== undefined &&
        !globalThis.window.confirm(
          "This is your incident card channel. Deactivating it means the incident card won't be posted to any channel until you pick a new one. Continue?",
        )) {
      return;
    }
    // Optimistically move from active to dismissed (and clear the card
    // designation locally if this was the card channel — the backend clears it too).
    const target = connectedChannels.find((c) => c.channel_id === channelId);
    setConnectedChannels((prev) => prev.filter((c) => c.channel_id !== channelId));
    if (target) {
      setDismissedChannels((prev) => [{ ...target, is_dismissed: true }, ...prev]);
    }
    if (isCard) setCardChannelId(null);
    try {
      await config.service.dismissChannel(channelId);
    } catch {
      await loadChannels(); // Reconcile on failure.
      toast({ title: "Error", description: "Failed to deactivate channel", variant: "destructive" });
    }
  };

  const handleSetCardChannel = async (channelId: string) => {
    const prev = cardChannelId;
    setCardChannelId(channelId); // optimistic
    setIsSettingCard(true);
    setCardPickerOpen(false);
    setCardPickerQuery("");
    try {
      await config.service.setCardChannel(channelId);
    } catch {
      setCardChannelId(prev);
      toast({
        title: "Error",
        description: "Failed to set the incident card channel. It must be an active channel.",
        variant: "destructive",
      });
    } finally {
      setIsSettingCard(false);
    }
  };

  const startEditingDescription = (c: ChatPlatformChannel) => {
    setEditingChannelId(c.channel_id);
    setEditingDraft(c.metadata_summary || "");
  };

  const cancelEditingDescription = () => {
    setEditingChannelId(null);
    setEditingDraft("");
  };

  const saveEditedDescription = async (channelId: string) => {
    const summary = editingDraft.trim();
    setConnectedChannels((prev) =>
      prev.map((c) =>
        c.channel_id === channelId ? { ...c, metadata_summary: summary, metadata_status: "ready" } : c,
      ),
    );
    setEditingChannelId(null);
    try {
      await config.service.updateChannelDescription(channelId, summary);
    } catch {
      await loadChannels();
      toast({ title: "Error", description: "Failed to update description", variant: "destructive" });
    }
  };

  // "Generate with AI" from inside the editor: close it and kick off the same
  // LLM generation as the regenerate action (result lands on next load).
  const handleGenerateFromEditor = (channelId: string) => {
    setEditingChannelId(null);
    // Fire-and-forget: it handles its own errors and the result lands via polling.
    void handleRegenerateDescription(channelId);
  };

  const handleRegenerateDescription = async (channelId: string) => {
    try {
      await config.service.regenerateChannelDescription(channelId);
      toast({ title: "Regenerating", description: "Channel description is being regenerated." });
      setConnectedChannels((prev) =>
        prev.map((c) => (c.channel_id === channelId ? { ...c, metadata_status: "generating" } : c)),
      );
      // Poll until the worker finishes so the spinner clears without a manual refresh.
      pollChannelsUntilSettled();
    } catch {
      toast({ title: "Error", description: "Failed to regenerate description", variant: "destructive" });
    }
  };

  // Activate the checked indexed channels: describe them + make them routable.
  const handleActivateSelected = async () => {
    const ids = Array.from(activateSelected);
    if (ids.length === 0) return;
    setIsActivating(true);
    // Optimistically flip to 'generating' so they jump into the active list.
    setConnectedChannels((prev) =>
      prev.map((c) => (activateSelected.has(c.channel_id) ? { ...c, metadata_status: "generating" } : c)),
    );
    try {
      const { queued } = await config.service.activateChannels(ids);
      // Remove only the ids we just submitted — preserve any selections the user
      // made while the request was in flight.
      setActivateSelected((prev) => {
        const requested = new Set(ids);
        return new Set([...prev].filter((id) => !requested.has(id)));
      });
      setActivateQuery("");
      // Bulk-activate returns before the worker inserts the joined rows, so tell
      // the poller to keep going until each submitted id actually appears in the
      // connected list (not just until pending rows clear).
      pollChannelsUntilSettled(0, false, ids);
      toast({
        title: "Activating channels",
        description: `Joining and describing ${queued} channel${queued === 1 ? "" : "s"}.`,
      });
    } catch (error) {
      await loadChannels(); // Reconcile optimistic flip on failure.
      // Show the backend's reason verbatim — it returns actionable 400s (e.g.
      // invalid channel_ids), and a generic message made those look like an
      // unexplained failure.
      toast({
        title: "Error",
        description: apiErrorMessage(error, "Failed to activate channels"),
        variant: "destructive",
      });
    } finally {
      setIsActivating(false);
    }
  };

  const toggleActivateSelected = (channelId: string) => {
    setActivateSelected((prev) => {
      const next = new Set(prev);
      // Toggle membership so the same click both selects and deselects.
      if (next.has(channelId)) next.delete(channelId);
      else next.add(channelId);
      return next;
    });
  };

  // Select/deselect every channel currently matching the search. Operates on the
  // filtered matches (passed in) so "Select all" after searching "oncall" grabs
  // exactly those, not the whole index.
  const toggleSelectAllMatches = (matchIds: string[], allSelected: boolean) => {
    setActivateSelected((prev) => {
      const next = new Set(prev);
      // All matches already selected → this acts as "Clear" for the matches.
      if (allSelected) matchIds.forEach((id) => next.delete(id));
      else matchIds.forEach((id) => next.add(id));
      return next;
    });
  };

  const persistPreference = async (key: string, enabled: boolean): Promise<boolean> => {
    try {
      const response = await fetch("/api/proxy/user-preferences", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, value: enabled }),
      });
      return response.ok;
    } catch {
      // Network/transport failure — treat as a failed write so the caller can
      // roll back this key specifically (rather than throwing and losing the
      // per-key success info from the other concurrent write).
      return false;
    }
  };

  const handleGuestAccess = async (enabled: boolean) => {
    if (!config.guestAccess) return;
    const prev = allowUnregistered;
    setAllowUnregistered(enabled);
    setSavingGuest(true);
    const ok = await persistPreference(config.guestAccess.preferenceKey, enabled);
    if (!ok) {
      setAllowUnregistered(prev);
      toast({
        title: "Error",
        description: "Couldn't save who can message Aurora from Slack.",
        variant: "destructive",
      });
    }
    setSavingGuest(false);
  };

  const saveSlackSwitch = async (key: PreferenceKey, enabled: boolean, failure: string) => {
    setSavingPrefs((prev) => ({ ...prev, [key]: true }));
    if (await persistPreference(key, enabled)) {
      setPreferences((prev) => ({ ...prev, [key]: enabled }));
    } else {
      toast({ title: failure, variant: "destructive" });
    }
    setSavingPrefs((prev) => ({ ...prev, [key]: false }));
  };

  const handleSourceReplies = (enabled: boolean) =>
    saveSlackSwitch("slack_investigation_complete_notifications", enabled, "Couldn't save alert thread replies");

  const handleGroupModeChange = async (
    group: typeof notificationGroups[number],
    mode: NotifyMode,
  ) => {
    const { start, end } = booleansFromMode(mode);
    // Snapshot for rollback if a write fails.
    const prevStart = preferences[group.startKey];
    const prevEnd = preferences[group.endKey];

    setPreferences((prev) => ({ ...prev, [group.startKey]: start, [group.endKey]: end }));
    setSavingPrefs((prev) => ({ ...prev, [group.id]: true }));

    try {
      // One dropdown maps to two prefs (start + end), so this is two writes.
      const [okStart, okEnd] = await Promise.all([
        persistPreference(group.startKey, start),
        persistPreference(group.endKey, end),
      ]);
      if (!okStart || !okEnd) {
        // Partial success: only roll back the key(s) whose write actually
        // failed — the succeeded one is already persisted on the backend, so
        // reverting it in the UI would desync the two.
        setPreferences((prev) => ({
          ...prev,
          ...(okStart ? {} : { [group.startKey]: prevStart }),
          ...(okEnd ? {} : { [group.endKey]: prevEnd }),
        }));
        throw new Error("Failed to save preference");
      }
    } catch {
      toast({
        title: "Error",
        description: "Failed to save notification preference",
        variant: "destructive",
      });
    } finally {
      setSavingPrefs((prev) => ({ ...prev, [group.id]: false }));
    }
  };

  const handleDisconnect = async () => {
    setIsDisconnecting(true);
    try {
      await config.service.disconnect();
      if (globalThis.window !== undefined) {
        localStorage.removeItem(config.connectedStorageKey);
        globalThis.window.dispatchEvent(new CustomEvent("providerStateChanged"));
      }
      // Fire-and-forget revalidation — we navigate away regardless.
      void queryClient.invalidate("/api/connectors/status", jsonFetcher);
      toast({ title: "Success", description: `${config.displayName} disconnected successfully` });
      router.push("/connectors");
    } catch (error: any) {
      toast({
        title: "Disconnect Failed",
        description: error.message || `Failed to disconnect ${config.displayName}`,
        variant: "destructive",
      });
    } finally {
      setIsDisconnecting(false);
      setShowDisconnectDialog(false);
    }
  };

  if (isLoadingStatus) {
    return (
      <div className="min-h-screen bg-black text-white flex items-center justify-center">
        <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
      </div>
    );
  }

  if (!platformStatus?.connected) {
    const displaced =
      config.id === "teams" && Boolean((platformStatus as TeamsStatus | null)?.displaced);
    const setupLabel = displaced
      ? "Connect in this organization"
      : config.id === "teams"
        ? "Continue Teams setup"
        : `Connect ${config.displayName}`;
    return (
      <div className="min-h-screen bg-black text-white p-8">
        <div className="max-w-lg mx-auto space-y-6">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => router.push("/connectors")}
            className="text-zinc-400 hover:text-white -ml-2"
          >
            <ArrowLeft className="h-4 w-4 mr-2" />
            Back to Connectors
          </Button>
          <div className="flex items-center gap-3">
            <div className="p-2 rounded-lg bg-white">
              <img src={config.logoSrc} alt={config.displayName} className="h-8 w-8" />
            </div>
            <h1 className="text-2xl font-bold">
              {displaced ? "Teams is connected in another organization" : `${config.displayName} not connected`}
            </h1>
          </div>
          <Card className="border-amber-500/40 bg-zinc-950">
            <CardHeader>
              <CardTitle className="text-lg flex items-center gap-2">
                <AlertCircle className="h-5 w-5 text-amber-500" />
                {displaced ? "This connection no longer receives messages" : "Connect before managing"}
              </CardTitle>
              <CardDescription>
                {displaced
                  ? (platformStatus as TeamsStatus).error ||
                    "This Microsoft Teams account is connected in another organization, so it no longer receives messages here."
                  : config.id === "teams"
                    ? "Finish step 1 (Connect in Aurora) on the setup page. Manage opens channel settings, notifications, and the bot check after OAuth."
                    : `Connect ${config.displayName} from the connectors page first. Manage is available after the connection succeeds.`}
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {statusLoadError && (
                <p className="text-sm text-destructive">{statusLoadError}</p>
              )}
              <div className="flex flex-wrap gap-2">
                <Button onClick={() => router.push(config.setupPath)}>{setupLabel}</Button>
                <Button variant="outline" onClick={() => void loadStatus()}>
                  <RefreshCw className="h-4 w-4 mr-2" />
                  Check again
                </Button>
              </div>
            </CardContent>
          </Card>
        </div>
      </div>
    );
  }

  // Split the active set (described / being described — the channels Aurora
  // actually engages) from the aware-only index ('skipped'). The main list shows
  // only the active set; indexed channels live under "Activate more channels".
  // The card channel (⭐) is pinned to the top so it's always visible even when
  // the list is long/scrolled; the rest keep their existing (recency) order.
  const activeChannels = connectedChannels
    .filter((c) => c.metadata_status !== "skipped")
    .sort((a, b) => {
      if (a.channel_id === cardChannelId) return -1;
      if (b.channel_id === cardChannelId) return 1;
      return 0;
    });
  const activeQ = activeQuery.trim().toLowerCase();
  const activeMatches = activeQ
    ? activeChannels.filter((c) => (c.channel_name || c.channel_id).toLowerCase().includes(activeQ))
    : activeChannels;
  // Inactive = everything the user can promote to Active: aware-only channels
  // (never activated, 'skipped', which arrive in `connected`) AND channels the
  // user deactivated (`dismissed`, a separate array from the API). Both are
  // silent to Aurora and share one "Inactive" section — activating either
  // restores + describes it.
  const inactiveChannels = [
    ...connectedChannels.filter((c) => c.metadata_status === "skipped"),
    ...dismissedChannels,
  ];
  // Display name for the currently-selected card channel (used in the picker
  // trigger). Falls back to the id if we don't have a name row.
  const cardChannel = activeChannels.find((c) => c.channel_id === cardChannelId);
  const cardChannelName = cardChannel?.channel_name || (cardChannelId ? cardChannelId : "");
  // Card picker only offers ACTIVE channels (the card must go to one Aurora
  // engages), filtered by the picker's search box.
  const cardPickerQ = cardPickerQuery.trim().toLowerCase();
  const cardPickerMatches = cardPickerQ
    ? activeChannels.filter((c) => (c.channel_name || c.channel_id).toLowerCase().includes(cardPickerQ))
    : activeChannels;
  // Only surface the card-channel picker when the card is actually posted for
  // something — if both event groups are "never", there's nothing to route.
  // A monitor's "found a problem" post goes to the card channel too.
  const anyCardEventEnabled = notificationGroups.some(
    (g) => modeFromBooleans(preferences[g.startKey], preferences[g.endKey]) !== "never",
  ) || (config.id === "slack" && (preferences.slack_monitor_found_notifications
    || (autoMonitorsEnabled && preferences.slack_auto_monitor_notifications)));
  const activateQ = activateQuery.trim().toLowerCase();
  const activateMatches = activateQ
    ? inactiveChannels.filter((c) => (c.channel_name || c.channel_id).toLowerCase().includes(activateQ))
    : inactiveChannels;

  return (
    <div className="min-h-screen bg-black text-white p-8">
      <div className="max-w-3xl mx-auto">
        <div className="flex items-center gap-4 mb-8">
          <Button
            variant="ghost"
            size="sm"
            onClick={() => router.push("/connectors")}
            className="text-zinc-400 hover:text-white"
          >
            <ArrowLeft className="h-4 w-4 mr-2" />
            Back to Connectors
          </Button>
        </div>
        <div className="flex items-center gap-3 mb-8">
          <div className="p-2 rounded-lg bg-white">
            <img src={config.logoSrc} alt={config.displayName} className="h-8 w-8" />
          </div>
          <div>
            <h1 className="text-2xl font-bold">{config.displayName} Integration</h1>
            <p className="text-sm text-zinc-400">Manage your {config.displayName} connection and notification preferences</p>
          </div>
        </div>

        {config.id === "teams" &&
          platformStatus?.connected &&
          !(platformStatus as TeamsStatus).setup_complete && (
          <TeamsSetupIncompleteBanner status={platformStatus as TeamsStatus} />
        )}

        {config.id === "teams" && !(platformStatus as TeamsStatus | null)?.setup_complete && (
          <Card className="mb-6 border-primary/40">
            <CardHeader>
              <CardTitle className="text-lg">{TEAMS_CUSTOMER_SETUP.headline}</CardTitle>
              <CardDescription>{TEAMS_CUSTOMER_SETUP.summary}</CardDescription>
            </CardHeader>
            <CardContent className="space-y-3 text-sm text-muted-foreground">
              <p className="text-xs text-amber-600 dark:text-amber-500/90">{TEAMS_CUSTOMER_SETUP.orderNote}</p>
              <ol className="list-decimal list-inside space-y-1 text-sm">
                <li>{TEAMS_CUSTOMER_SETUP.oauthTitle.replace(/^\d+\.\s*/, "")}</li>
                <li>{TEAMS_CUSTOMER_SETUP.installTitle.replace(/^\d+\.\s*/, "")}</li>
                <li>{TEAMS_CUSTOMER_SETUP.verifyTitle.replace(/^\d+\.\s*/, "")}</li>
              </ol>
              <p className="text-xs">
                {config.copy.activateHint}{" "}
                <a href="/teams/setup" className="text-primary hover:underline">
                  Full setup steps
                </a>
                {" · "}
                <a
                  href={TEAMS_APP_DOWNLOAD_URL}
                  className="text-primary hover:underline"
                >
                  Download Teams app
                </a>
                {" · "}
                <a
                  href={TEAMS_SETUP_DOCS_URL}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-primary hover:underline"
                >
                  Operator docs
                </a>
              </p>
            </CardContent>
          </Card>
        )}

        {/* Connection Info */}
        <Card className="mb-6">
          <CardHeader>
            <CardTitle className="text-lg">Connection</CardTitle>
            <CardDescription>Your current {config.displayName} connection</CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            {platformStatus && (
              <>
                <div className="flex items-center gap-2">
                  <span className="text-sm text-muted-foreground font-medium w-32">Workspace:</span>
                  {"team_url" in platformStatus && platformStatus.team_url ? (
                    <a
                      href={platformStatus.team_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-sm font-semibold text-primary hover:underline"
                    >
                      {platformStatus.team_name || config.displayName}
                    </a>
                  ) : (
                    <span className="text-sm font-semibold">{platformStatus.team_name || config.displayName}</span>
                  )}
                </div>
                {"team_id" in platformStatus && platformStatus.team_id && (
                  <div className="flex items-center gap-2">
                    <span className="text-sm text-muted-foreground font-medium w-32">Team ID:</span>
                    <span className="text-sm text-muted-foreground">{platformStatus.team_id}</span>
                  </div>
                )}
                {"tenant_id" in platformStatus && platformStatus.tenant_id && (
                  <div className="flex items-center gap-2">
                    <span className="text-sm text-muted-foreground font-medium w-32">Tenant ID:</span>
                    <span className="text-sm text-muted-foreground">{platformStatus.tenant_id}</span>
                  </div>
                )}
                {platformStatus.incidents_channel_name && (
                  <div className="flex items-center gap-2">
                    <span className="text-sm text-muted-foreground font-medium w-32">Channel:</span>
                    <span className="text-sm font-semibold">#{platformStatus.incidents_channel_name}</span>
                  </div>
                )}
              </>
            )}
          </CardContent>
        </Card>

        {config.guestAccess && (
          <Card className="mb-6">
            <CardHeader>
              <CardTitle className="text-lg flex items-center gap-2">
                <Users className="h-5 w-5" />
                Who can message Aurora
              </CardTitle>
              <CardDescription>
                Aurora matches the email on the Slack profile to an Aurora account
                and answers with that person&apos;s role and team access.
              </CardDescription>
            </CardHeader>
            <CardContent>
              <div className={`flex items-center justify-between gap-4 p-4 border rounded-lg ${admin && !guestPrefError ? "" : "opacity-50"}`}>
                <div className="space-y-1">
                  <h4 className="font-medium text-sm">Allow people without an Aurora account</h4>
                  <p className="text-xs text-muted-foreground">
                    When on, a Slack member whose email isn&apos;t an Aurora user can still @mention Aurora.
                    Those questions run as a general viewer. When off, only people with an account can.
                  </p>
                  {guestPrefError && (
                    <p className="text-xs text-destructive">{guestPrefError}</p>
                  )}
                </div>
                <Switch
                  checked={guestPrefReady ? allowUnregistered : false}
                  onCheckedChange={handleGuestAccess}
                  disabled={isLoadingPrefs || savingGuest || !admin || !guestPrefReady}
                  aria-label="Allow people without an Aurora account"
                />
              </div>
            </CardContent>
          </Card>
        )}

        {/* Incident Card & Notifications */}
        <Card className="mb-6">
          <CardHeader>
            <CardTitle className="text-lg flex items-center gap-2">
              <Bell className="h-5 w-5" />
              Notifications
            </CardTitle>
            <CardDescription>
              Aurora can also send investigation findings to relevant team channels.
              Configure team routing in the {config.displayName} memory below.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            {config.id === "slack" && (
              <div className="flex items-center justify-between gap-4 p-4 border rounded-lg">
                <div>
                  <h4 className="font-medium text-sm">Alert thread replies</h4>
                  <p className="text-xs text-muted-foreground">
                    Reply with the completed RCA in the original CloudWatch, Sentry, PagerDuty, incident.io, Google Cloud Monitoring, or Vercel alert thread, wherever it was posted.
                  </p>
                </div>
                <Switch
                  aria-label="Alert thread replies"
                  checked={preferences.slack_investigation_complete_notifications}
                  onCheckedChange={handleSourceReplies}
                  disabled={!prefsLoaded || isLoadingPrefs || savingPrefs.slack_investigation_complete_notifications || !canWrite}
                />
              </div>
            )}
            {config.id === "slack" && (
              <div className="flex items-center justify-between gap-4 p-4 border rounded-lg">
                <div>
                  <h4 className="font-medium text-sm">Reply in thread</h4>
                  <p className="text-xs text-muted-foreground">
                    On: the RCA is a reply under the alert or incident post. Off: the RCA is its own message in that channel.
                  </p>
                </div>
                <Switch
                  aria-label="Reply in thread"
                  checked={preferences.slack_rca_reply_in_thread}
                  onCheckedChange={(enabled) =>
                    saveSlackSwitch("slack_rca_reply_in_thread", enabled, "Couldn't save reply in thread")}
                  disabled={!prefsLoaded || isLoadingPrefs || savingPrefs.slack_rca_reply_in_thread || !canWrite}
                />
              </div>
            )}
            {config.id === "slack" && (
              <div className="flex items-center justify-between gap-4 p-4 border rounded-lg">
                <div>
                  <h4 className="font-medium text-sm">Pin the RCA in the incident channel</h4>
                  <p className="text-xs text-muted-foreground">
                    When an incident.io incident has its own Slack channel, Aurora pins the RCA it posts there. Needs Alert thread replies on, and the pins:write scope on the Slack app.
                  </p>
                </div>
                <Switch
                  aria-label="Pin the RCA in the incident channel"
                  checked={preferences.slack_rca_pin_in_incident_channel && preferences.slack_investigation_complete_notifications}
                  onCheckedChange={(enabled) =>
                    saveSlackSwitch("slack_rca_pin_in_incident_channel", enabled, "Couldn't save the pin setting")}
                  disabled={!prefsLoaded || isLoadingPrefs || savingPrefs.slack_rca_pin_in_incident_channel || !canWrite
                    || !preferences.slack_investigation_complete_notifications}
                />
              </div>
            )}
            {config.id === "slack" && (
              <div className="flex items-center justify-between gap-4 p-4 border rounded-lg">
                <div>
                  <h4 className="font-medium text-sm">Announce investigations in the incident channel</h4>
                  <p className="text-xs text-muted-foreground">
                    When an incident.io incident has its own Slack channel, Aurora posts there when it starts investigating. Needs Alert thread replies on, here and on the incident.io connector.
                  </p>
                </div>
                <Switch
                  aria-label="Announce investigations in the incident channel"
                  checked={preferences.slack_incident_channel_announcements && preferences.slack_investigation_complete_notifications}
                  onCheckedChange={(enabled) =>
                    saveSlackSwitch("slack_incident_channel_announcements", enabled, "Couldn't save the announcement setting")}
                  disabled={!prefsLoaded || isLoadingPrefs || savingPrefs.slack_incident_channel_announcements || !canWrite
                    || !preferences.slack_investigation_complete_notifications}
                />
              </div>
            )}
            {config.id === "slack" && (
              <div className="flex items-center justify-between gap-4 p-4 border rounded-lg">
                <div>
                  <h4 className="font-medium text-sm">When a monitor finds a problem</h4>
                  <p className="text-xs text-muted-foreground">
                    Post in the card channel right away, naming the monitor and who set it up. Off: people hear once, when the root cause is known.
                  </p>
                </div>
                <Switch
                  aria-label="When a monitor finds a problem"
                  checked={preferences.slack_monitor_found_notifications}
                  onCheckedChange={(enabled) =>
                    saveSlackSwitch("slack_monitor_found_notifications", enabled, "Couldn't save the monitor setting")}
                  disabled={!prefsLoaded || isLoadingPrefs || savingPrefs.slack_monitor_found_notifications || !canWrite}
                />
              </div>
            )}
            {config.id === "slack" && autoMonitorsEnabled && (
              <div className="flex items-center justify-between gap-4 p-4 border rounded-lg">
                <div>
                  <h4 className="font-medium text-sm">Posts about monitors Aurora sets up by itself</h4>
                  <p className="text-xs text-muted-foreground">
                    Post in the card channel when Aurora cannot read an account, and ask before deleting a monitor whose service is gone. The monitors Aurora makes show on the Monitoring page. Off: Aurora still makes them, posts nothing and never asks, so the monitor of a service that is gone stays until someone deletes it.
                  </p>
                </div>
                <Switch
                  aria-label="Posts about monitors Aurora sets up by itself"
                  checked={preferences.slack_auto_monitor_notifications}
                  onCheckedChange={(enabled) =>
                    saveSlackSwitch("slack_auto_monitor_notifications", enabled, "Couldn't save the automatic monitors setting")}
                  disabled={!prefsLoaded || isLoadingPrefs || savingPrefs.slack_auto_monitor_notifications || !canWrite}
                />
              </div>
            )}
            {/* Per-event card behaviour: never / on start / on end / both. */}
            <div>
              <h4 className="text-sm font-medium mb-1">When to post the card</h4>
              <p className="text-xs text-muted-foreground mb-3">
                Choose when Aurora posts status cards to the selected channel.
              </p>
              <div className="space-y-4">
            {notificationGroups.map((group) => {
              const mode = modeFromBooleans(preferences[group.startKey], preferences[group.endKey]);
              return (
                <div
                  key={group.id}
                  className={`flex items-center justify-between p-4 border rounded-lg ${canWrite ? "" : "opacity-50"}`}
                >
                  <div className="space-y-1 flex-1">
                    <h4 className="font-medium text-sm">{group.label}</h4>
                    <p className="text-xs text-muted-foreground">{group.description}</p>
                  </div>
                  <Select
                    value={mode}
                    onValueChange={(v) => handleGroupModeChange(group, v as NotifyMode)}
                    disabled={isLoadingPrefs || savingPrefs[group.id] || !canWrite}
                  >
                    <SelectTrigger className="w-44 ml-4">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {(["never", "start", "end", "both"] as NotifyMode[]).map((m) => (
                        <SelectItem key={m} value={m}>
                          {NOTIFY_MODE_LABELS[m]}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              );
            })}
              </div>
            </div>

            {/* Card channel picker — only relevant once the card is posted for
                at least one event (both "never" ⇒ nothing to route, so hide it). */}
            {anyCardEventEnabled && (
              <div className="flex items-center justify-between gap-4 p-4 border rounded-lg">
                <div className="space-y-1 flex-1 min-w-0">
                  <h4 className="font-medium text-sm">Card channel</h4>
                  <p className="text-xs text-muted-foreground">
                    Choose an active channel for status cards.
                  </p>
                </div>
                <Popover open={cardPickerOpen} onOpenChange={setCardPickerOpen}>
                  <PopoverTrigger asChild>
                    <Button
                      variant="outline"
                      role="combobox"
                      aria-expanded={cardPickerOpen}
                      className="w-56 justify-between shrink-0"
                      disabled={!canWrite || isSettingCard || activeChannels.length === 0}
                    >
                      <span className="truncate">
                        {cardChannelName ? `#${cardChannelName}` : "Select a channel…"}
                      </span>
                      {isSettingCard
                        ? <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
                        : <ChevronsUpDown className="h-4 w-4 shrink-0 opacity-50" />}
                    </Button>
                  </PopoverTrigger>
                  <PopoverContent className="w-56 p-0" align="end">
                    <div className="relative border-b">
                      <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
                      <input
                        autoFocus
                        value={cardPickerQuery}
                        onChange={(e) => setCardPickerQuery(e.target.value)}
                        placeholder="Search channels…"
                        className="w-full bg-transparent py-2 pl-9 pr-2 text-sm outline-none"
                      />
                    </div>
                    <div className="max-h-56 overflow-y-auto py-1">
                      {cardPickerMatches.length === 0 ? (
                        <p className="px-3 py-2 text-xs text-muted-foreground">No channels match.</p>
                      ) : cardPickerMatches.map((c) => (
                        <button
                          key={c.channel_id}
                          type="button"
                          className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-sm hover:bg-accent"
                          onClick={() => handleSetCardChannel(c.channel_id)}
                        >
                          <Check className={`h-4 w-4 shrink-0 ${c.channel_id === cardChannelId ? "opacity-100" : "opacity-0"}`} />
                          <span className="truncate">#{c.channel_name || c.channel_id}</span>
                        </button>
                      ))}
                    </div>
                  </PopoverContent>
                </Popover>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Channel Awareness */}
        <Card className="mb-6">
          <CardHeader>
            <div className="min-w-0">
              <CardTitle className="text-lg flex items-center gap-2">
                <ChannelIcon className="h-5 w-5" />
                Channels
              </CardTitle>
              <CardDescription>
                Aurora is automatically aware of every channel it can see, and writes a
                description for the ones it&apos;s been invited to — so it engages where it&apos;s a
                member, like a teammate. It uses those descriptions to decide where to post about
                incidents. For any other channel, generate a description on demand to make it
                routable, edit a description, or deactivate channels that aren&apos;t relevant —
                Aurora leaves those channels, so re-invite it to bring one back.
              </CardDescription>
            </div>
          </CardHeader>
          <CardContent className="space-y-6">
            {isLoadingChannels ? (
              <div className="flex items-center justify-center py-6">
                <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" />
              </div>
            ) : (
              <>
                {/* Active channels: description + inline edit, generate, dismiss */}
                {activeChannels.length === 0 ? (
                  <p className="text-xs text-muted-foreground">{config.copy.emptyActive}</p>
                ) : (
                  <div className="space-y-3">
                    <div className="flex items-center gap-2">
                      <span className="h-2 w-2 rounded-full bg-emerald-500" />
                      <h3 className="text-base font-semibold text-foreground">
                        Active channels
                        <span className="ml-1.5 text-sm font-normal text-muted-foreground">({activeChannels.length})</span>
                      </h3>
                    </div>
                    <p className="text-xs text-muted-foreground -mt-1">
                      Aurora posts free-form teammate messages in these channels when relevant.
                      Status cards go to the channel selected under Notifications.
                    </p>
                    {/* Search over the active list, so a long membership stays
                        manageable (mirrors the activate panel's search). */}
                    {activeChannels.length > 5 && (
                      <div className="relative">
                        <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
                        <Input
                          value={activeQuery}
                          onChange={(e) => setActiveQuery(e.target.value)}
                          placeholder="Search active channels by name"
                          className="pl-9 text-sm"
                        />
                      </div>
                    )}
                    {/* Scrollable so a large active set doesn't stretch the page;
                        the section keeps a fixed max height and scrolls inside. */}
                    <div className="max-h-96 overflow-y-auto space-y-3 pr-1">
                    {activeMatches.length === 0 ? (
                      <p className="text-xs text-muted-foreground">No active channels match.</p>
                    ) : activeMatches.map((c) => (
                      <div key={c.channel_id} className="p-2 rounded-md border border-border space-y-1">
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex items-center gap-2 min-w-0">
                            <span className="text-sm font-semibold truncate">#{c.channel_name || c.channel_id}</span>
                            {c.channel_type && c.channel_type !== "unknown" && (
                              <span className="text-[10px] uppercase tracking-wide px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-300">
                                {c.channel_type}
                              </span>
                            )}
                            {c.detected_platform && (
                              <span className="text-[10px] px-1.5 py-0.5 rounded bg-blue-950 text-blue-300">
                                {c.detected_platform}
                              </span>
                            )}
                          </div>
                          <div className="flex items-center gap-1 shrink-0">
                            {canWrite && (
                              <>
                                <Button
                                  variant="ghost"
                                  size="sm"
                                  className="h-7 w-7 p-0 text-zinc-400 hover:text-white"
                                  title="Edit or generate description"
                                  onClick={() => startEditingDescription(c)}
                                >
                                  <Pencil className="h-3.5 w-3.5" />
                                </Button>
                                <Button
                                  variant="ghost"
                                  size="sm"
                                  className="h-7 w-7 p-0 text-zinc-400 hover:text-destructive"
                                  title={c.channel_id === cardChannelId
                                    ? "Deactivate (this is the card channel — the card will stop posting until you pick a new one)"
                                    : "Deactivate (Aurora leaves this channel — re-invite it to reactivate)"}
                                  onClick={() => handleDismissChannel(c.channel_id)}
                                >
                                  <X className="h-4 w-4" />
                                </Button>
                              </>
                            )}
                          </div>
                        </div>

                        {/* Description shows inline like the GitHub repos list —
                            clamped to 2 lines so long, multi-line summaries don't
                            blow up the row. Editing (below) reveals the full text. */}
                        {editingChannelId !== c.channel_id && (
                          <div className="text-xs">
                            {c.metadata_status === "generating" || c.metadata_status === "pending" ? (
                              <span className="flex items-center gap-1.5 text-muted-foreground">
                                <Loader2 className="h-3 w-3 animate-spin" />
                                Generating description…
                              </span>
                            ) : c.metadata_status === "error" ? (
                              <span className="text-red-400">Couldn&apos;t generate a description — edit to add one.</span>
                            ) : c.metadata_summary ? (
                              <p className="text-muted-foreground line-clamp-2">
                                {c.metadata_summary.replace(/\*\*/g, "")}
                              </p>
                            ) : (
                              <span className="text-muted-foreground/70 italic">No description yet.</span>
                            )}
                          </div>
                        )}

                        {/* Full description only shows while editing — keeps rows lean. */}
                        {editingChannelId === c.channel_id && (
                          <div className="space-y-2">
                            <textarea
                              value={editingDraft}
                              onChange={(e) => setEditingDraft(e.target.value)}
                              rows={3}
                              className="w-full text-xs rounded-md border bg-background p-2"
                              placeholder="Describe what this channel is for and which team/service it serves."
                            />
                            <div className="flex items-center justify-between gap-2">
                              {/* Let AI draft the description in-place instead of typing it. */}
                              <Button
                                variant="ghost"
                                size="sm"
                                className="h-6 px-2 text-xs text-zinc-400 hover:text-white"
                                onClick={() => handleGenerateFromEditor(c.channel_id)}
                              >
                                <RefreshCw className="h-3 w-3 mr-1" />
                                {c.metadata_summary ? "Regenerate with AI" : "Generate with AI"}
                              </Button>
                              <div className="flex gap-2">
                                <Button variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={cancelEditingDescription}>
                                  Cancel
                                </Button>
                                <Button size="sm" className="h-6 px-2 text-xs" onClick={() => saveEditedDescription(c.channel_id)}>
                                  Save
                                </Button>
                              </div>
                            </div>
                          </div>
                        )}
                      </div>
                    ))}
                    </div>
                  </div>
                )}

                {/* Inactive channels: aware-only index + user-deactivated
                    channels, together. Search, pick, and activate to promote
                    any of them to Active (describe + route). */}
                {canWrite && inactiveChannels.length > 0 && (
                  <div className="space-y-2 pt-4 mt-4 border-t border-border">
                    <button
                      type="button"
                      className="group flex items-center gap-2 w-full text-left"
                      onClick={() => setShowActivate((s) => !s)}
                    >
                      {showActivate ? <ChevronDown className="h-4 w-4 text-muted-foreground" /> : <ChevronRight className="h-4 w-4 text-muted-foreground" />}
                      <span className="h-2 w-2 rounded-full bg-zinc-500" />
                      <h3 className="text-base font-semibold text-foreground group-hover:text-white">
                        Inactive channels
                        <span className="ml-1.5 text-sm font-normal text-muted-foreground">({inactiveChannels.length} aware, not active)</span>
                      </h3>
                    </button>
                    {showActivate && (
                      <div className="space-y-3 rounded-lg border p-3">
                        <p className="text-xs text-muted-foreground">
                          Channels Aurora is aware of but doesn&apos;t post to — either not activated
                          yet, or deactivated. Search, pick the ones you want (e.g. all your{" "}
                          <span className="font-mono">oncall</span> channels), and activate — Aurora
                          will describe them and start posting there.
                        </p>
                        <div className="relative">
                          <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
                          <Input
                            value={activateQuery}
                            onChange={(e) => setActivateQuery(e.target.value)}
                            placeholder="Search channels by name (e.g. oncall, payments, alerts)"
                            className="pl-9 text-sm"
                          />
                        </div>
                        {activateMatches.length > 0 && (() => {
                          const matchIds = activateMatches.map((c) => c.channel_id);
                          const allSelected = matchIds.every((id) => activateSelected.has(id));
                          return (
                            <div className="flex items-center gap-2 px-1">
                              <Checkbox
                                id="activate-select-all"
                                checked={allSelected}
                                onCheckedChange={() => toggleSelectAllMatches(matchIds, allSelected)}
                              />
                              <label htmlFor="activate-select-all" className="text-xs text-muted-foreground cursor-pointer">
                                {allSelected
                                  ? `Clear all ${matchIds.length}`
                                  : `Select all ${matchIds.length}${activateQuery.trim() ? " matching" : ""}`}
                              </label>
                            </div>
                          );
                        })()}
                        <div className="max-h-64 overflow-y-auto rounded-md border divide-y divide-zinc-800">
                          {activateMatches.length === 0 ? (
                            <p className="p-3 text-xs text-muted-foreground">No channels match.</p>
                          ) : (
                            activateMatches.map((c) => (
                              <label
                                key={c.channel_id}
                                htmlFor={`activate-${c.channel_id}`}
                                className="flex items-center gap-2 p-2 cursor-pointer hover:bg-zinc-900/50"
                              >
                                <Checkbox
                                  id={`activate-${c.channel_id}`}
                                  checked={activateSelected.has(c.channel_id)}
                                  onCheckedChange={() => toggleActivateSelected(c.channel_id)}
                                />
                                <span className="text-sm truncate">#{c.channel_name || c.channel_id}</span>
                                {c.channel_type && c.channel_type !== "unknown" && (
                                  <span className="text-[10px] uppercase tracking-wide px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-300 ml-auto shrink-0">
                                    {c.channel_type}
                                  </span>
                                )}
                              </label>
                            ))
                          )}
                        </div>
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-xs text-muted-foreground">
                            {activateSelected.size} selected
                          </span>
                          <Button
                            size="sm"
                            className="h-7"
                            disabled={activateSelected.size === 0 || isActivating}
                            onClick={handleActivateSelected}
                          >
                            {isActivating ? (
                              <Loader2 className="h-3.5 w-3.5 mr-1.5 animate-spin" />
                            ) : (
                              <Plus className="h-3.5 w-3.5 mr-1.5" />
                            )}
                            Activate selected
                          </Button>
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </>
            )}
          </CardContent>
        </Card>

        {/* Slack Memory — the teammate policy that governs tone/routing, mirrored
            from the shared memory system so it's editable in context here. */}
        <MemoryCard canWrite={canEditMemory} />

        {/* Danger Zone */}
        <Card className="border-destructive/50">
          <CardHeader>
            <CardTitle className="text-lg text-destructive">Danger Zone</CardTitle>
            <CardDescription>
              {config.copy.disconnectBlurb}
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Button
              variant="destructive"
              onClick={() => setShowDisconnectDialog(true)}
              disabled={isDisconnecting || !canWrite}
            >
              {isDisconnecting ? (
                <>
                  <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                  Disconnecting...
                </>
              ) : (
                <>
                  <LogOut className="h-4 w-4 mr-2" />
                  Disconnect {config.displayName}
                </>
              )}
            </Button>
          </CardContent>
        </Card>
      </div>

      <DisconnectConfirmDialog
        open={showDisconnectDialog}
        onOpenChange={setShowDisconnectDialog}
        connectorName={config.connectorName}
        onConfirm={handleDisconnect}
      />
    </div>
  );
}
