"use client";

import React, { useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { Button } from "@/components/ui/button";
import { Card, CardHeader, CardTitle, CardContent, CardFooter } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Check, Clock, ExternalLink, AlertCircle, Loader2, LogOut, KeyRound, Settings, Lock } from "lucide-react";
import { useToast } from "@/hooks/use-toast";
import { useConnectorStatus } from "@/hooks/use-connector-status";
import { googleChatService } from "@/lib/services/google-chat";
import { useConnectorOAuth } from "@/hooks/use-connector-oauth";
import { ConnectorDialogs } from "./ConnectorDialogs";
import { ConnectorCardContent } from "./ConnectorCardContent";
import type { ConnectorConfig } from "./types";
import { useGitHubStatus } from "@/hooks/use-github-status";
import { useBitbucketStatus } from "@/hooks/use-bitbucket-status";
import { useGraphDiscoveryStatus } from "@/hooks/use-graph-discovery-status";
import { useUser } from "@/hooks/useAuthHooks";
import { canWrite as checkCanWrite } from "@/lib/roles";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { DisconnectConfirmDialog } from "@/components/ui/disconnect-confirm-dialog";

function TwoTierBadge({ isAuthenticated, isConnected }: { isAuthenticated: boolean; isConnected: boolean }) {
  if (!isAuthenticated) return null;
  return isConnected ? (
    <div className="flex items-center gap-1 text-green-600 dark:text-green-500">
      <Check className="h-4 w-4" />
      <span className="text-xs font-medium">Connected</span>
    </div>
  ) : (
    <div className="flex items-center gap-1 text-yellow-600 dark:text-yellow-500">
      <AlertCircle className="h-4 w-4" />
      <span className="text-xs font-medium">Available</span>
    </div>
  );
}

function GitHubStatusBadge() {
  const { isAuthenticated, isConnected } = useGitHubStatus();
  return <TwoTierBadge isAuthenticated={isAuthenticated} isConnected={isConnected} />;
}

function BitbucketStatusBadge() {
  const { isAuthenticated, isConnected } = useBitbucketStatus();
  return <TwoTierBadge isAuthenticated={isAuthenticated} isConnected={isConnected} />;
}

function TeamsStatusBadge({ status }: { status: { connected?: boolean; setup_complete?: boolean; displaced?: boolean; error?: string } | null }) {
  if (status?.displaced) {
    return (
      <TooltipProvider>
        <Tooltip>
          <TooltipTrigger asChild>
            <div tabIndex={0} className="flex items-center gap-1 text-amber-600 dark:text-amber-400 cursor-default">
              <AlertCircle className="h-4 w-4" />
              <span className="text-xs font-medium">Connected elsewhere</span>
            </div>
          </TooltipTrigger>
          <TooltipContent side="bottom" className="max-w-xs text-xs">
            {status.error ||
              "This Microsoft Teams account is connected in another organization, so it no longer receives messages here."}
          </TooltipContent>
        </Tooltip>
      </TooltipProvider>
    );
  }
  if (!status?.connected) return null;
  if (status.setup_complete) {
    return (
      <div className="flex items-center gap-1 text-green-600 dark:text-green-500">
        <Check className="h-4 w-4" />
        <span className="text-xs font-medium">Connected</span>
      </div>
    );
  }
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <div className="flex items-center gap-1 text-amber-600 dark:text-amber-400 cursor-default">
            <AlertCircle className="h-4 w-4" />
            <span className="text-xs font-medium">Setup incomplete</span>
          </div>
        </TooltipTrigger>
        <TooltipContent side="bottom" className="max-w-xs text-xs">
          OAuth is done. In each team, add your org’s Aurora app from Teams → Apps, then @mention
          the bot in a channel.
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

interface ConnectorCardProps {
  connector: ConnectorConfig;
  connectedOverride?: boolean;
  // Set up, and waiting for the platform's first request to show it works.
  setupPending?: boolean;
}

// Otherwise the dialog reopens by itself when the card next mounts.
function clearConnectParam() {
  const url = new URL(globalThis.location.href);
  if (!url.searchParams.has("connect")) return;
  url.searchParams.delete("connect");
  globalThis.history.replaceState(null, "", url.toString());
}

export default function ConnectorCard({ connector, connectedOverride, setupPending = false }: Readonly<ConnectorCardProps>) {
  const router = useRouter();
  const { toast } = useToast();
  const { user } = useUser();
  const canWrite = checkCanWrite(user?.role);
  const userId = user?.id ?? null;
  const searchParams = useSearchParams();
  const [showGitHubDialog, setShowGitHubDialog] = useState(connector.id === "github" && searchParams.get("connect") === "github");
  const [showBitbucketDialog, setShowBitbucketDialog] = useState(false);
  const [showGcpDialog, setShowGcpDialog] = useState(false);
  const [showOvhDialog, setShowOvhDialog] = useState(false);
  const [showScalewayDialog, setShowScalewayDialog] = useState(false);
  const [showAzureDialog, setShowAzureDialog] = useState(false);
  const [showNotionDialog, setShowNotionDialog] = useState(false);
  const [isConnectingOAuth, setIsConnectingOAuth] = useState(false);
  const [showDisconnectDialog, setShowDisconnectDialog] = useState(false);

  const {
    isConnected,
    setIsConnected,
    isCheckingConnection,
    isLoadingDetails,
    slackStatus,
    teamsStatus,
    googleChatStatus,
    checkGitHubStatus,
  } = useConnectorStatus(connector, userId, connectedOverride);

  // Graph discovery status (only active for supported cloud providers)
  const { syncStatus } = useGraphDiscoveryStatus(connector.id, isConnected, userId);

  const {
    isConnecting: isConnectingOAuthHandler,
    handleSlackOAuth,
  } = useConnectorOAuth(connector, userId);

  const isConnecting = isConnectingOAuth || isConnectingOAuthHandler;
  const connectLabel = setupPending ? "Finish setup" : "Connect";
  // Slack Manage only opens the page, which viewers can already open by URL.
  const slackManageOpen = connector.id === "slack" && isConnected;
  const buttonLocked = !canWrite && !slackManageOpen;

  const handleDisconnect = async () => {
    if (connector.id === "google_chat") {
      setIsConnectingOAuth(true);
      try {
        await googleChatService.disconnect();
        setIsConnected(false);
        if (typeof window !== "undefined") {
          localStorage.removeItem('isGoogleChatConnected');
          window.dispatchEvent(new CustomEvent("providerStateChanged"));
        }
        toast({
          title: "Success",
          description: "Google Chat disconnected successfully",
        });
      } catch (error: any) {
        console.error("Google Chat disconnect error:", error);
        toast({
          title: "Disconnect Failed",
          description: error.message || "Failed to disconnect Google Chat",
          variant: "destructive",
        });
      } finally {
        setIsConnectingOAuth(false);
        setShowDisconnectDialog(false);
      }
    }
  };

  const handleConnect = async () => {
    if (connector.id === "github") {
      setShowGitHubDialog(true);
      return;
    }

    if (connector.id === "bitbucket") {
      setShowBitbucketDialog(true);
      return;
    }

    if (connector.id === "gitlab") {
      router.push("/gitlab/connect");
      return;
    }

    if (connector.id === "slack") {
      if (!isConnected) {
        await handleSlackOAuth();
      } else {
        router.push("/slack/manage");
      }
      return;
    }

    if (connector.id === "teams") {
      if (!isConnected) {
        router.push("/teams/setup");
      } else {
        router.push("/teams/manage");
      }
      return;
    }

    if (connector.id === "google_chat") {
      if (!isConnected) {
        router.push("/google-chat/setup");
      } else {
        setShowDisconnectDialog(true);
      }
      return;
    }

    if (connector.id === "gcp") {
      if (!isConnected) {
        router.push("/gcp/auth");
      } else {
        setShowGcpDialog(true);
      }
      return;
    }

    if (connector.id === "azure") {
      if (!isConnected) {
        router.push("/azure/auth");
      } else {
        setShowAzureDialog(true);
      }
      return;
    }

    if (connector.id === "ovh") {
      if (!isConnected) {
        router.push("/ovh/onboarding");
      } else {
        setShowOvhDialog(true);
      }
      return;
    }

    if (connector.id === "scaleway") {
      if (!isConnected) {
        router.push("/scaleway/onboarding");
      } else {
        setShowScalewayDialog(true);
      }
      return;
    }

    if (connector.id === "onprem") {
      if (!isConnected) {
        router.push("/settings/ssh-keys");
      } else {
        router.push("/vm-config");
      }
      return;
    }

    if (connector.id === "notion") {
      if (!isConnected) {
        router.push("/notion/connect");
      } else {
        setShowNotionDialog(true);
      }
      return;
    }

    if (connector.path) {
      router.push(connector.path);
    } else if (connector.onConnect) {
      await connector.onConnect(null);
    }
  };

  const handleViewAlerts = () => {
    if (connector.alertsPath) {
      router.push(connector.alertsPath);
    }
  };

  const IconComponent = connector.icon;

  function renderStatusBadge() {
    if (connector.id === "github") {
      return <GitHubStatusBadge />;
    }
    if (connector.id === "bitbucket") {
      return <BitbucketStatusBadge />;
    }
    if (connector.id === "teams") {
      return <TeamsStatusBadge status={teamsStatus} />;
    }

    if (connector.id === "onprem" && isCheckingConnection) {
      return (
        <div className="flex items-center gap-1 text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" />
          <span className="text-xs font-medium">Checking...</span>
        </div>
      );
    }

    if (isConnected && connector.id !== "teams") {
      return (
        <div className="flex items-center gap-1 text-green-600 dark:text-green-500">
          <Check className="h-4 w-4" />
          <span className="text-xs font-medium">Connected</span>
        </div>
      );
    }

    if (setupPending) {
      return (
        <div className="flex items-center gap-1 text-amber-600 dark:text-amber-400">
          <Clock className="h-4 w-4" />
          <span className="text-xs font-medium whitespace-nowrap">Waiting</span>
        </div>
      );
    }

    return null;
  }

  return (
    <>
      <Card className="flex flex-col hover:shadow-lg transition-all duration-200 hover:border-primary/50">
        <CardHeader>
          <div className="flex items-start justify-between">
            <div className="flex items-center gap-3">
              <div className={`p-2 rounded-lg ${connector.iconBgColor || "bg-muted"}`}>
                {connector.iconPath ? (
                  <div className="relative h-6 w-6">
                    <img src={connector.iconPath} alt={`${connector.name} icon`} className={`h-6 w-6 object-contain ${connector.iconClassName || ""}`} />
                  </div>
                ) : IconComponent ? (
                  <IconComponent className={`h-6 w-6 ${connector.iconColor || "text-foreground"}`} />
                ) : null}
              </div>
              <div>
                <CardTitle className="text-lg">{connector.name}</CardTitle>
                {connector.category && (
                  <Badge variant="outline" className="mt-1 text-xs">
                    {connector.category}
                  </Badge>
                )}
            </div>
          </div>
            {renderStatusBadge()}
          </div>
        </CardHeader>
        
        <CardContent className="flex-1">
          {connector.id === "slack" && isConnected ? (
            <ConnectorCardContent
              isLoading={isLoadingDetails}
              slackStatus={slackStatus}
              description={connector.description}
            />
          ) : connector.id === "google_chat" && isConnected ? (
            <ConnectorCardContent
              isLoading={isLoadingDetails}
              googleChatStatus={googleChatStatus}
              description={connector.description}
            />
          ) : (
            <ConnectorCardContent
              isLoading={false}
              description={connector.description}
            />
          )}
          {syncStatus !== "idle" && (
            <div className="flex items-center gap-1.5 mt-2 text-xs">
              {syncStatus === "building" && (
                <>
                  <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" />
                  <span className="text-muted-foreground">Building dependency graph...</span>
                </>
              )}
              {syncStatus === "synced" && (
                <>
                  <Check className="h-3 w-3 text-green-600 dark:text-green-500" />
                  <span className="text-green-600 dark:text-green-500">Graph synced</span>
                </>
              )}
              {syncStatus === "error" && (
                <>
                  <AlertCircle className="h-3 w-3 text-red-600 dark:text-red-500" />
                  <span className="text-red-600 dark:text-red-500">Graph sync failed</span>
                </>
              )}
            </div>
          )}
        </CardContent>
        
        <CardFooter className="flex flex-col gap-2">
          {connector.id === 'onprem' ? (
            <div className="flex gap-2 w-full flex-wrap">
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="flex-1 min-w-[120px]">
                      <Button
                        onClick={() => router.push("/settings/ssh-keys")}
                        className="w-full bg-white text-black hover:bg-gray-100"
                        disabled={!canWrite}
                      >
                        {!canWrite ? <Lock className="h-4 w-4 mr-2 shrink-0" /> : <KeyRound className="h-4 w-4 mr-2 shrink-0" />}
                        <span className="truncate">SSH Keys</span>
                      </Button>
                    </span>
                  </TooltipTrigger>
                  {!canWrite && (
                    <TooltipContent>
                      <p>Editor or Admin role required</p>
                    </TooltipContent>
                  )}
                </Tooltip>
              </TooltipProvider>
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="flex-1 min-w-[120px]">
                      <Button
                        onClick={() => router.push("/vm-config")}
                        className="w-full bg-white text-black hover:bg-gray-100"
                        disabled={!canWrite}
                      >
                        {!canWrite ? <Lock className="h-4 w-4 mr-2 shrink-0" /> : <Settings className="h-4 w-4 mr-2 shrink-0" />}
                        <span className="truncate">VM Config</span>
                      </Button>
                    </span>
                  </TooltipTrigger>
                  {!canWrite && (
                    <TooltipContent>
                      <p>Editor or Admin role required</p>
                    </TooltipContent>
                  )}
                </Tooltip>
              </TooltipProvider>
            </div>
          ) : (
            <>
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="w-full">
                      <Button 
                        onClick={handleConnect} 
                        className="w-full"
                        variant={isConnected ? "outline" : "default"}
                        disabled={isConnecting || buttonLocked}
                      >
                        {isConnecting ? (
                          <>
                            <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                            {connector.id === "google_chat" && isConnected ? "Disconnecting..." : "Connecting..."}
                          </>
                        ) : connector.id === "slack" && isConnected ? (
                          <>
                            <ExternalLink className="h-4 w-4 mr-2" />
                            Manage
                          </>
                        ) : connector.id === "google_chat" && isConnected ? (
                          <>
                            <LogOut className="h-4 w-4 mr-2" />
                            Disconnect
                          </>
                        ) : isConnected ? (
                          !canWrite ? (
                            <>
                              <Lock className="h-4 w-4 mr-2" />
                              {connector.id === 'kubectl' ? 'Manage Clusters' : 'Manage'}
                            </>
                          ) : (
                            <>
                              <ExternalLink className="h-4 w-4 mr-2" />
                              {connector.id === 'kubectl' ? 'Manage Clusters' : 'Manage'}
                            </>
                          )
                        ) : !canWrite ? (
                          <>
                            <Lock className="h-4 w-4 mr-2" />
                            {connectLabel}
                          </>
                        ) : (
                          connectLabel
                        )}
                      </Button>
                    </span>
                  </TooltipTrigger>
                  {buttonLocked && (
                    <TooltipContent>
                      <p>Editor or Admin role required</p>
                    </TooltipContent>
                  )}
                </Tooltip>
              </TooltipProvider>
              
              {isConnected && connector.id === 'kubectl' && (
                <Button
                  onClick={() => router.push('/kubectl/auth')}
                  className="w-full"
                  variant="secondary"
                >
                  Add Cluster
                </Button>
              )}
            </>
          )}
          
          {isConnected && connector.alertsPath && (
            <Button
              onClick={handleViewAlerts}
              className="w-full"
              variant="secondary"
            >
              <AlertCircle className="h-4 w-4 mr-2" />
              {connector.alertsLabel ?? "View Alerts"}
            </Button>
          )}
        </CardFooter>
      </Card>
      
      <ConnectorDialogs
        connectorId={connector.id}
        showGitHubDialog={showGitHubDialog}
        showBitbucketDialog={showBitbucketDialog}
        showGcpDialog={showGcpDialog}
        showAzureDialog={showAzureDialog}
        showOvhDialog={showOvhDialog}
        showScalewayDialog={showScalewayDialog}
        showNotionDialog={showNotionDialog}
        onGitHubDialogChange={(open) => {
          setShowGitHubDialog(open);
          if (!open) clearConnectParam();
          if (!open) {
            checkGitHubStatus();
            window.dispatchEvent(new Event('providerStateChanged'));
          }
        }}
        onBitbucketDialogChange={(open) => {
          setShowBitbucketDialog(open);
          if (!open) {
            window.dispatchEvent(new Event('providerStateChanged'));
          }
        }}
        onGcpDialogChange={setShowGcpDialog}
        onAzureDialogChange={setShowAzureDialog}
        onOvhDialogChange={setShowOvhDialog}
        onScalewayDialogChange={setShowScalewayDialog}
        onNotionDialogChange={setShowNotionDialog}
        onGitHubDialogClose={() => {
          setShowGitHubDialog(false);
          clearConnectParam();
        }}
      />

      <DisconnectConfirmDialog
        open={showDisconnectDialog}
        onOpenChange={setShowDisconnectDialog}
        connectorName={connector.name}
        onConfirm={handleDisconnect}
      />
    </>
  );
}
