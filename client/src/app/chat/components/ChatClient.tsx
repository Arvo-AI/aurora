"use client";

import React, { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { useUser, useAuth } from '@/hooks/useAuthHooks';
import { canWrite } from '@/lib/roles';
import { getEnv } from '@/lib/env';
import { useRouter } from "next/navigation";
import { Eye, Loader2, Lock } from "lucide-react";
import dynamic from "next/dynamic";
// Core chat components
import { MessageList } from "@/components/chat/message-list";
import EnhancedChatInput from "@/components/chat/enhanced-chat-input";
import EmptyStateHeader from "@/components/chat/empty-state-header";
import { ChatShareControl, CHAT_VISIBILITY_EVENT, type ChatVisibility, type ChatVisibilityEventDetail } from "@/components/chat/chat-share-control";

// Dynamic imports for heavy components
const DynamicPrompts = dynamic(() => import("@/components/DynamicPrompts"), {
  ssr: false,
  loading: () => <div className="h-20 bg-muted animate-pulse rounded mt-6 w-full max-w-3xl" />
});

// Hooks and utilities
import { useWebSocket } from "@/hooks/useWebSocket";
import { ChatAccessDeniedError, useChatHistory } from "@/hooks/useChatHistory";
import { Button } from "@/components/ui/button";
import { DISPATCH_SUBAGENT_TOOL_NAME, Message } from "../types";
import { useStreamingMessages } from '@/hooks/useStreamingMessages';
import { useMessageHandler } from '@/hooks/useMessageHandler';
import { SimpleChatUiState } from '@/hooks/useSessionPersistence';
import { useSessionLoader } from '@/hooks/useSessionLoader';
import { useChatExpansion } from '@/app/components/ClientShell';
import { useChatCancellation } from '@/hooks/useChatCancellation';
import SessionUsagePanel from "@/components/SessionUsagePanel";
import SubAgentDetailPanel from "@/components/chat/subagent-detail-panel";
import { useSessionUsage } from '@/hooks/useSessionUsage';
import { useChatSendHandlers } from "./useChatSendHandlers";
import { useQuery } from "@/lib/query";

interface ChatClientProps {
  initialSessionId?: string;
  shouldStartNewChat?: boolean;
  initialMessage?: string;
  incidentContext?: string;
  initialMode?: string;
  /** The chat opens with the RCA button on (from Declare incident). */
  initialRca?: boolean;
}

export default function ChatClient({ initialSessionId, shouldStartNewChat, initialMessage: initialMessageProp, incidentContext, initialMode, initialRca = false }: ChatClientProps) {
  const { user, isLoaded } = useUser();
  const { role } = useAuth();
  const router = useRouter();
  
  // Resolve initial message from prop (URL) or sessionStorage (long commands).
  // We only read sessionStorage here; removal happens after the message is sent
  // to avoid React 18 StrictMode double-invocation clearing it prematurely.
  const [initialMessage] = useState<string | undefined>(() => {
    if (initialMessageProp) return initialMessageProp;
    if (typeof window !== 'undefined') {
      return sessionStorage.getItem('pendingChatMessage') ?? undefined;
    }
    return undefined;
  });
  
  // Core state
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [images, setImages] = useState<Array<{file: File, preview: string}>>([]);
  const [userId, setUserId] = useState<string | null>(null);
  const [currentSessionId, setCurrentSessionId] = useState<string | null>(null);
  const [isLoadingSessionMessages, setIsLoadingSessionMessages] = useState(false);
  const [hasCreatedSession, setHasCreatedSession] = useState(false);
  // Set when the linked chat exists but this person may not read it (403).
  const [accessDeniedMessage, setAccessDeniedMessage] = useState<string | null>(null);
  const justCreatedSessionRef = useRef<string | null>(null);
  const lastLoadedSessionRef = useRef<string | null>(null);
  const initialMessageSentRef = useRef<boolean>(false);
  const [activeIncidentContext, setActiveIncidentContext] = useState<string | undefined>(incidentContext);
  // Null until the org setting loads. Viewers stay read-only during that gap.
  const [viewerChat, setViewerChat] = useState<boolean | null>(role === "viewer" ? null : true);
  useEffect(() => {
    if (role !== "viewer") {
      setViewerChat(true);
      return;
    }
    // Role just became viewer. The previous true would leave chat open
    // until this request comes back.
    setViewerChat(null);
    let cancelled = false;
    fetch("/api/org/viewer-run")
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => { if (!cancelled) setViewerChat(Boolean(data?.chat)); })
      .catch(() => { if (!cancelled) setViewerChat(false); });
    return () => { cancelled = true; };
  }, [role]);

  // Multi-agent dispatch panel state
  const [selectedSubAgent, setSelectedSubAgent] = useState<{
    agentId: string;
    childSessionId?: string;
    roleName?: string;
    purpose?: string;
  } | null>(null);
  const [linkedIncidentId, setLinkedIncidentId] = useState<string | undefined>(undefined);
  // Who the open chat belongs to and who can see it, from the backend. Null
  // until it loads (and for a new chat), which keeps today's behavior.
  const [sessionAccess, setSessionAccess] = useState<{
    sessionId: string;
    isOwn: boolean;
    visibility: ChatVisibility;
    canShare: boolean;
  } | null>(null);
  // The access lookup for this session failed (not a 404). Until it succeeds
  // the chat is treated as read-only rather than assumed to be the viewer's.
  const [accessFailedFor, setAccessFailedFor] = useState<string | null>(null);
  // Apply a visibility change to the open chat. The owner can switch either
  // way; anyone else (an admin) can only make it private, so once it is
  // private they can no longer share it.
  const applyVisibility = useCallback((changedSessionId: string, visibility: ChatVisibility) => {
    setSessionAccess((prev) =>
      prev && prev.sessionId === changedSessionId
        ? { ...prev, visibility, canShare: prev.isOwn || (visibility === "org" && prev.canShare) }
        : prev,
    );
  }, []);
  // Changes made from the history sidebar.
  useEffect(() => {
    const onChange = (e: Event) => {
      const detail = (e as CustomEvent<ChatVisibilityEventDetail>).detail;
      if (detail) applyVisibility(detail.sessionId, detail.visibility);
    };
    window.addEventListener(CHAT_VISIBILITY_EVENT, onChange);
    return () => window.removeEventListener(CHAT_VISIBILITY_EVENT, onChange);
  }, [applyVisibility]);

  const [selectedAction, setSelectedAction] = useState<{ id: string; name: string } | null>(null);
  const clearSelectedAction = useCallback(() => setSelectedAction(null), []);

  
  // Modular streaming message handling
  const streamingMessages = useStreamingMessages();
  const { checkIsStreaming, finishStreamingMessage, cleanup: cleanupStreaming } = streamingMessages;

  // Chat history integration
  const { createSession, loadSession } = useChatHistory();

  // Layout context integration for chat history navigation
  const { 
    setOnChatSessionSelect, 
    setOnNewChat, 
    setCurrentChatSessionId,
    refreshChatHistory
  } = useChatExpansion();

  // Message handling callbacks
  const onNewMessage = useCallback((message: Message) => {
    setMessages(prev => [...prev, message]);
  }, []);

  const onUpdateMessage = useCallback((messageId: number, updater: (message: Message) => Message) => {
    setMessages(prev => prev.map(msg => 
      msg.id === messageId ? updater(msg) : msg
    ));
  }, []);

  const onUpdateAllMessages = useCallback((updater: (messages: Message[]) => Message[]) => {
    setMessages(updater);
  }, []);

  const onClearMessages = useCallback(() => {
    setMessages([]);
  }, []);

  const onMessagesLoaded = useCallback((loadedMessages: Message[]) => {
    setMessages(loadedMessages);
  }, []);

  // Chat history handlers
  const handleChatSessionSelect = useCallback(async (sessionId: string) => {
    router.push(`/chat?sessionId=${sessionId}`);
  }, [router]);

  const handleNewChat = useCallback(() => {
    router.push('/chat');
  }, [router]);

  const { data: actionsData } = useQuery<{ id: string; name: string }[] | { actions: { id: string; name: string }[] }>(
    '/api/actions',
    async (key: string, signal: AbortSignal) => {
      const res = await fetch(key, { credentials: 'include', signal });
      if (!res.ok) return { actions: [] };
      return res.json();
    },
    { staleTime: 60_000, revalidateOnEvents: ['actionsStateChanged'] },
  );
  const availableActions = Array.isArray(actionsData) ? actionsData : (actionsData?.actions ?? []);

  const {
    selectedModel,
    setSelectedModel,
    selectedMode,
    setSelectedMode,
    selectedProviders,
    setSelectedProviders,
    isSending,
    setIsSending,
    handleSend,
    handlePromptClick,
  } = useChatSendHandlers({
    userId,
    currentSessionId,
    setCurrentSessionId,
    hasCreatedSession,
    setHasCreatedSession,
    createSession,
    router,
    onNewMessage,
    justCreatedSessionRef,
    onSessionCreated: refreshChatHistory,
    images,
    availableActions,
    selectedAction,
    clearSelectedAction,
  });

  const onSendingStateChange = useCallback((sending: boolean) => {
    setIsSending(sending);

    if (!sending && justCreatedSessionRef.current) {
      setTimeout(() => {
        justCreatedSessionRef.current = null;
      }, 100);
    }
  }, [setIsSending]);

  // Session-level token usage tracking
  const sessionUsage = useSessionUsage(currentSessionId);

  // Modular message handler
  const { handleWebSocketMessage } = useMessageHandler({
    streaming: streamingMessages,
    onNewMessage,
    onUpdateMessage,
    onSendingStateChange,
    isSending,
    onUpdateAllMessages,
    hasCreatedSession,
    justCreatedSessionRef,
    currentSessionId,
    onUsageUpdate: sessionUsage.handleUsageUpdate,
    onUsageFinal: sessionUsage.handleUsageFinal,
  });

  const onUiStateLoaded = useCallback((uiState: SimpleChatUiState) => {
    if (uiState.selectedModel) setSelectedModel(uiState.selectedModel);
    if (uiState.selectedMode) setSelectedMode(uiState.selectedMode);
    if (uiState.selectedProviders) setSelectedProviders(uiState.selectedProviders);
    if (uiState.input) setInput(uiState.input);
  }, [setSelectedModel, setSelectedMode, setSelectedProviders]);

  // Apply initial mode from URL parameter (e.g., from suggestion execution)
  useEffect(() => {
    if (initialMode) {
      setSelectedMode(initialMode);
    }
  }, [initialMode, setSelectedMode]);

  // Session loader for loading existing chat history
  const { loadSessionData } = useSessionLoader({
    onMessagesLoaded,
    onUiStateLoaded,
    onClearMessages,
  });

  // Note: UI state is now saved by the backend with each message
  // No need for frontend auto-save anymore

  // WebSocket integration
  const chatWebSocket = useWebSocket({
    url: getEnv('NEXT_PUBLIC_WEBSOCKET_URL') || '',
    userId: userId,
    onMessage: handleWebSocketMessage,
    onConnect: () => {
      console.log('Connected to chatbot WebSocket');
    },
    onDisconnect: () => {
      console.log('Chat WebSocket disconnected');
      setIsSending(false);
    },
    onError: (error) => {
      console.error('Chat WebSocket error:', error);
      setIsSending(false);
    }
  });

  const [rcaActive, setRcaActive] = useState(initialRca);
  // The page stays mounted when only the URL changes (Declare incident's
  // /chat?rca=true, then a plain new chat), so follow the URL: without this RCA
  // stayed on and the next ordinary message started an investigation.
  useEffect(() => { setRcaActive(initialRca); }, [initialRca]);

  const handleSendWithInput = useCallback(async () => {
    let finalMessage = input.trim();
    
    // Prepend incident context if present
    if (finalMessage && activeIncidentContext) {
      try {
        const ctx = JSON.parse(activeIncidentContext);
        const contextPrefix = `[INCIDENT CONTEXT]\nTitle: ${ctx.title ?? 'N/A'}\nSeverity: ${ctx.severity ?? 'N/A'}\nService: ${ctx.service ?? 'N/A'}\nSummary: ${ctx.summary ?? 'N/A'}\nRaw Alert: ${ctx.rawAlert ?? 'N/A'}\n\n[USER QUESTION]\n`;
        finalMessage = contextPrefix + finalMessage;
        setActiveIncidentContext(undefined); // Clear after first message
      } catch (e) {
        console.error('Failed to parse incident context:', e);
        setActiveIncidentContext(undefined);
      }
    }
    
    const sent = await handleSend(finalMessage || input, chatWebSocket, undefined, rcaActive ? { triggerRca: true } : undefined);
    if (sent) {
      setInput("");
      setImages([]);
      setRcaActive(false);
    }
  }, [chatWebSocket, handleSend, input, activeIncidentContext, rcaActive]);

  const handlePromptClickWithSocket = useCallback((prompt: string) => {
    setInput(prompt);
    handlePromptClick(prompt, chatWebSocket);
  }, [chatWebSocket, handlePromptClick]);

  // Chat cancellation functionality
  const { cancelCurrentMessage } = useChatCancellation({
    userId,
    sessionId: currentSessionId,
    webSocket: {
      isConnected: chatWebSocket.isConnected,
      send: chatWebSocket.send
    },
    wsRef: chatWebSocket.wsRef // Pass wsRef for better state checking
  });

  // Handle cancel button click
  const handleCancel = useCallback(async () => {
    try {
      await cancelCurrentMessage();
      setIsSending(false);
      sessionUsage.handleCancel();
      const finalMessage = finishStreamingMessage();
      if (finalMessage) {
        onNewMessage(finalMessage);
      }
    } catch (error) {
      console.error('Error cancelling message:', error);
    }
  }, [cancelCurrentMessage, finishStreamingMessage, onNewMessage, sessionUsage]);

  // Reset streaming/sending state when switching sessions to avoid stale in-flight UI
  const previousSessionIdRef = useRef<string | null>(null);
  useEffect(() => {
    const previousSessionId = previousSessionIdRef.current;
    if (previousSessionId && previousSessionId !== currentSessionId) {
      if (checkIsStreaming()) {
        const finalMessage = finishStreamingMessage();
        if (finalMessage) {
          onNewMessage(finalMessage);
        }
      }
      cleanupStreaming();
      setIsSending(false);
      justCreatedSessionRef.current = null;
    }
    previousSessionIdRef.current = currentSessionId;
  }, [checkIsStreaming, cleanupStreaming, currentSessionId, finishStreamingMessage, setIsSending]);

  // Cleanup streaming timeout on unmount
  useEffect(() => {
    return () => {
      cleanupStreaming();
    };
  }, [cleanupStreaming]);

  // Resolve linked incident_id for the active chat session. Used to wire the
  // multi-agent dispatch detail panel to /api/incidents/:id/findings/:agentId.
  // Hits the existing /api/chat-sessions/:id proxy which exposes incident_id.
  // If no session is loaded the panel cannot open and this stays undefined.
  useEffect(() => {
    setSelectedSubAgent(null);
    setSessionAccess(null);
    setAccessFailedFor(null);
    if (!currentSessionId) {
      setLinkedIncidentId(undefined);
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(`/api/chat-sessions/${currentSessionId}`, {
          method: "GET",
          cache: "no-store",
          credentials: "include",
        });
        if (cancelled) return;
        if (!res.ok) {
          setLinkedIncidentId(undefined);
          if (res.status === 404) {
            // Not saved yet: a new chat, which is the viewer's own.
            setSessionAccess({ sessionId: currentSessionId, isOwn: true, visibility: "private", canShare: false });
          } else {
            setAccessFailedFor(currentSessionId);
          }
          return;
        }
        const data = await res.json();
        const id = data?.incident_id;
        if (!cancelled) {
          setLinkedIncidentId(typeof id === "string" && id.length > 0 ? id : undefined);
          setSessionAccess({
            sessionId: currentSessionId,
            isOwn: data?.is_own !== false,
            visibility: data?.visibility === "org" ? "org" : "private",
            canShare: data?.can_share === true,
          });
        }
      } catch {
        if (!cancelled) {
          setLinkedIncidentId(undefined);
          setAccessFailedFor(currentSessionId);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [currentSessionId]);

  // Initialize user and session
  useEffect(() => {
    if (!isLoaded) return;
    
    const initializeUserAndSession = async () => {
      let effectiveUserId: string;
      
      if (user) {
        effectiveUserId = user.id;
      } else {
        console.warn('[ChatClient] No authenticated user, redirecting to sign-in');
        router.replace('/sign-in');
        return;
      }
      
      setUserId(effectiveUserId);
    };
    
    initializeUserAndSession();
  }, [user, isLoaded]);

  // Load session once user is determined
  useEffect(() => {
    if (!userId) return;

    // New chat (no sessionId): clear previous session state
    if (!initialSessionId) {
      setAccessDeniedMessage(null);
      if (currentSessionId) {
        setCurrentSessionId(null);
        setHasCreatedSession(false);
        onClearMessages();
        lastLoadedSessionRef.current = null;
      }
      return;
    }
    
    // Skip if we've already loaded this session
    if (lastLoadedSessionRef.current === initialSessionId) {
      return;
    }
    
    const loadInitialSession = async () => {
      const isNewSession = currentSessionId !== initialSessionId;
      
      // Only update state if actually different
      if (isNewSession || currentSessionId === null) {
        setCurrentSessionId(initialSessionId);
        setHasCreatedSession(true);
        lastLoadedSessionRef.current = initialSessionId;
        
        // Load session if not just created by us
        if (justCreatedSessionRef.current !== initialSessionId) {
          setIsLoadingSessionMessages(true);
          setAccessDeniedMessage(null);
          onClearMessages(); // Clear existing messages before loading new session
          try {
            const loaded = await loadSessionData(initialSessionId);
            if (!loaded) {
              console.warn(`Failed to load session ${initialSessionId}`);
              setHasCreatedSession(false);
            }
          } catch (error) {
            if (error instanceof ChatAccessDeniedError) {
              setAccessDeniedMessage(error.message);
              setHasCreatedSession(false);
            } else {
              console.error('Error loading session:', error);
            }
          } finally {
            setIsLoadingSessionMessages(false);
          }
        }
      }
    };
    
    loadInitialSession();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId, initialSessionId]);

  // Register chat handlers with layout context
  useEffect(() => {
    setOnChatSessionSelect(() => handleChatSessionSelect);
    setOnNewChat(() => handleNewChat);
    setCurrentChatSessionId(currentSessionId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [handleChatSessionSelect, handleNewChat, currentSessionId]);

  // A viewer whose chat is off must not auto-send a link's initial message.
  const viewerMaySend = role !== "viewer" || viewerChat === true;
  // Nor into an existing chat until we know the viewer may write to it: their
  // own chat, or an incident chat. A new chat has no session yet.
  const resolvedAccess = sessionAccess && sessionAccess.sessionId === currentSessionId ? sessionAccess : null;
  const mayWriteThisChat = !currentSessionId || (!!resolvedAccess && (resolvedAccess.isOwn || !!linkedIncidentId));

  // Auto-send initial message from URL or sessionStorage (e.g., Next Steps execution)
  useEffect(() => {
    if (initialMessage && chatWebSocket.isReady && userId && !isLoadingSessionMessages && !isSending && viewerMaySend && mayWriteThisChat && !initialMessageSentRef.current) {
      initialMessageSentRef.current = true;
      const timer = setTimeout(() => {
        handleSend(initialMessage, chatWebSocket).then((success) => {
          if (success) {
            sessionStorage.removeItem('pendingChatMessage');
            const sessionIdToUse = currentSessionId;
            window.history.replaceState({}, '', `/chat${sessionIdToUse ? `?sessionId=${sessionIdToUse}` : ''}`);
          } else {
            // Reset so the effect can retry when conditions are met again
            initialMessageSentRef.current = false;
          }
        });
      }, 500);
      return () => clearTimeout(timer);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialMessage, chatWebSocket.isReady, userId, isLoadingSessionMessages, isSending, viewerMaySend, mayWriteThisChat]);

  // Memoized message list
  const memoizedMessages = useMemo(() => {
    if (streamingMessages.currentStreamingMessage) {
      return [...messages, streamingMessages.currentStreamingMessage];
    }
    return messages;
  }, [messages, streamingMessages.currentStreamingMessage]);

  // Show loading state for user or session
  if (!isLoaded || isLoadingSessionMessages) {
    return (
      <div className="flex h-screen items-center justify-center">
        <div className="flex flex-col items-center gap-3">
          <Loader2 className="h-8 w-8 animate-spin" />
          {isLoadingSessionMessages && (
            <span className="text-sm text-muted-foreground">Loading conversation...</span>
          )}
          {!isLoaded && (
            <span className="text-sm text-muted-foreground">Loading user...</span>
          )}
        </div>
      </div>
    );
  }

  // The linked chat exists but isn't this person's to read: say so, never a blank chat.
  if (accessDeniedMessage) {
    return (
      <div className="flex h-full w-full items-center justify-center px-4 py-16">
        <div className="flex max-w-md flex-col items-center gap-3 text-center">
          <Lock className="h-8 w-8 text-muted-foreground" aria-hidden="true" />
          <h2 className="text-base font-medium">You can&apos;t open this chat</h2>
          <p className="text-sm text-muted-foreground">{accessDeniedMessage}</p>
          <Button variant="outline" size="sm" className="mt-2" onClick={handleNewChat}>
            Start a new chat
          </Button>
        </div>
      </div>
    );
  }

  // Show empty state when no messages, otherwise show chat interface
  const hasMessages = memoizedMessages.length > 0;

  // Someone else's chat (shared with the org, or opened by an auditor) is
  // read-only: only its owner can keep sending. Incident chats keep their own
  // rule (incidents:write), so they are left as they were.
  const access = resolvedAccess;
  const accessUnknown = !!currentSessionId && accessFailedFor === currentSessionId;
  // Lookup still in flight for an existing chat: keep the composer disabled
  // until we know whose chat it is (a 404 resolves at once as a new chat).
  const accessPending = !!currentSessionId && !access && !accessUnknown;
  const viewingOthersChat = !!access && !access.isOwn;
  const othersChatReadOnly = (viewingOthersChat && !linkedIncidentId) || accessUnknown;
  const isReadOnly = othersChatReadOnly || (role === "viewer" ? viewerChat !== true : !canWrite(role));
  const readOnlyNote = accessUnknown
    ? "Couldn't confirm your access to this chat. Reload to try again."
    : othersChatReadOnly
    ? "Only the owner of this chat can send messages in it."
    : role === "viewer"
      ? "Chat isn't enabled for viewers in this organization."
      : "Read-only access. Editors and admins can interact with infrastructure.";
  const showShare = !!access && !!currentSessionId && (access.canShare || access.visibility === "org");

  if (hasMessages) {
    // Standard chat interface with messages
    const showSubAgentPanel = !!(selectedSubAgent && linkedIncidentId);
    return (
      <div className="flex h-full w-full overflow-hidden">
        <div className="flex flex-1 min-w-0 flex-col overflow-hidden">

        {(showShare || othersChatReadOnly) && (
          <div className="flex flex-shrink-0 items-center justify-end gap-3 border-b border-border/40 px-4 py-1.5">
            {othersChatReadOnly && (
              <p className="mr-auto flex items-center gap-1.5 text-xs text-muted-foreground">
                <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                {accessUnknown
                  ? "Couldn't confirm your access to this chat."
                  : access?.visibility === "org"
                  ? "Shared with your org. You're viewing it read-only."
                  : "You're viewing another member's chat read-only."}
              </p>
            )}
            {showShare && access && currentSessionId && (
              <ChatShareControl
                sessionId={currentSessionId}
                visibility={access.visibility}
                canShare={access.canShare}
                onVisibilityChange={applyVisibility}
              />
            )}
          </div>
        )}

        {/* Messages — full-width so scrollbar sits at page edge */}
        <div className="flex-1 min-h-0">
            <MessageList
              key={currentSessionId || "new"}
              messages={memoizedMessages}
              sendRaw={chatWebSocket.sendRaw}
              onUpdateMessage={onUpdateMessage}
              sessionId={currentSessionId || undefined}
              userId={userId || undefined}
              incidentId={linkedIncidentId}
              onSelectSubAgent={(agentId, childSessionId) => {
                // Look up role/purpose from messages so the panel can render
                // the brief without an extra round-trip.
                let roleName: string | undefined;
                let purpose: string | undefined;
                for (const msg of memoizedMessages) {
                  const tc = msg.toolCalls?.find(t =>
                    t.tool_name === DISPATCH_SUBAGENT_TOOL_NAME &&
                    (() => {
                      try {
                        const p = typeof t.input === "string" ? JSON.parse(t.input) : t.input;
                        return p?.agent_id === agentId;
                      } catch {
                        return false;
                      }
                    })()
                  );
                  if (tc) {
                    try {
                      const p = typeof tc.input === "string" ? JSON.parse(tc.input) : tc.input;
                      roleName = p?.role_name;
                      purpose = p?.purpose;
                    } catch {
                      // ignore
                    }
                    break;
                  }
                }
                setSelectedSubAgent({ agentId, childSessionId, roleName, purpose });
              }}
            />
        </div>

        {/* Enhanced Input */}
        <div className="p-4 relative z-10 bg-background flex-shrink-0">
          <div className="max-w-4xl mx-auto space-y-2">
            <SessionUsagePanel sessionUsage={sessionUsage} isSending={isSending} />
            {isReadOnly ? (
              <p className="text-sm text-muted-foreground py-2">{readOnlyNote}</p>
            ) : (
            <EnhancedChatInput
              input={input}
              setInput={setInput}
              onSend={handleSendWithInput}
              rcaActive={rcaActive}
              onToggleRCA={() => setRcaActive(prev => !prev)}
              isSending={isSending}
              selectedModel={selectedModel}
              onModelChange={setSelectedModel}
              selectedMode={selectedMode}
              onModeChange={setSelectedMode}
              selectedProviders={selectedProviders}
              placeholder="Ask anything..."
              onCancel={handleCancel}
              disabled={isSending || accessPending}
              incidentContext={activeIncidentContext}
              onRemoveContext={() => setActiveIncidentContext(undefined)}
              images={images}
              onImagesChange={setImages}
              actions={availableActions}
              selectedAction={selectedAction}
              onActionSelect={setSelectedAction}
            />
            )}
          </div>
        </div>
        </div>

        {showSubAgentPanel && (
          <SubAgentDetailPanel
            incidentId={linkedIncidentId!}
            agentId={selectedSubAgent!.agentId}
            roleName={selectedSubAgent!.roleName}
            purpose={selectedSubAgent!.purpose}
            onClose={() => setSelectedSubAgent(null)}
          />
        )}
      </div>
    );
  }

  // Empty state with original interface design
  return (
    <div>

      {/* Empty state content */}
      <div className="flex-1 flex flex-col items-center justify-center min-h-0 py-8 pt-28">
        <div className="w-full max-w-5xl px-4 flex flex-col items-center mx-auto">
          <EmptyStateHeader />
          
          {isReadOnly ? (
            <p className="text-sm text-muted-foreground py-4">{readOnlyNote}</p>
          ) : (
          <>
          <EnhancedChatInput
            input={input}
            setInput={setInput}
            onSend={handleSendWithInput}
            rcaActive={rcaActive}
            onToggleRCA={() => setRcaActive(prev => !prev)}
            isSending={isSending}
            selectedModel={selectedModel}
            onModelChange={setSelectedModel}
            selectedMode={selectedMode}
            onModeChange={setSelectedMode}
            selectedProviders={selectedProviders}
            placeholder="Ask anything..."
            onCancel={handleCancel}
            disabled={isSending || accessPending}
            incidentContext={activeIncidentContext}
            onRemoveContext={() => setActiveIncidentContext(undefined)}
            images={images}
            onImagesChange={setImages}
            actions={availableActions}
            selectedAction={selectedAction}
            onActionSelect={setSelectedAction}
          />
          
          <div className="w-full max-w-3xl mt-6">
            <DynamicPrompts 
              onPromptClick={(prompt: string) => {
                // Same rule as the composer: no send until access is known.
                if (accessPending) return;
                handlePromptClickWithSocket(prompt);
              }}
              className=""
            />
          </div>
          </>
          )}
        </div>
      </div>
    </div>
  );
}
