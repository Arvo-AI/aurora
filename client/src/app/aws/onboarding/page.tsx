"use client";

import React, { useState, useEffect, useCallback } from 'react';
import { useRouter } from 'next/navigation';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { 
  Loader2, 
  CheckCircle, 
  AlertCircle, 
  Copy,
  Cloud,
  Info,
  Download,
  Trash2,
  Upload,
  Search,
  ShieldAlert
} from 'lucide-react';
import { Alert, AlertDescription } from '@/components/ui/alert';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import ConnectorAuthGuard from "@/components/connectors/ConnectorAuthGuard";
import { AlertThreadReplyToggle } from "@/components/connectors/AlertThreadReplyToggle";
import { copyToClipboard } from '@/lib/utils';
import { useToast } from '@/hooks/use-toast';
import { Switch } from '@/components/ui/switch';
import { useQuery, queryClient, jsonFetcher, fetchR } from '@/lib/query';

interface OnboardingData {
  workspaceId: string;
  externalId: string;
  status: 'not_started' | 'fully_configured';
  roleArn?: string;
  auroraAccountId?: string;
}

interface ConnectedAccount {
  account_id: string;
  role_arn: string;
  read_only_role_arn?: string;
  region?: string;
  connection_method?: string;
  last_verified_at?: string;
}

interface BulkResult {
  accountId: string;
  success: boolean;
  error?: string;
}

// Helper function to format AWS error messages for better UX
const formatAWSErrorMessage = (message: string): { title: string; description: string; isDetailed: boolean } => {
  if (message.includes('Aurora cannot assume this role') || 
      message.includes('Access denied when assuming role') ||
      message.includes('Cannot access AWS data') ||
      message.includes('Please verify:')) {
    
    const lines = message.split('\n');
    const title = lines[0];
    const description = lines.slice(1).join('\n').trim();
    
    return {
      title,
      description,
      isDetailed: true
    };
  }
  
  return {
    title: 'Configuration Error',
    description: message,
    isDetailed: false
  };
};

function RoleTypeToggle({ value, onChange }: { value: 'ReadOnly' | 'Admin'; onChange: (v: 'ReadOnly' | 'Admin') => void }) {
  return (
    <div className="flex items-center gap-3">
      <div className="relative grid grid-cols-2 bg-white/5 border border-white/10 rounded-lg p-0.5 w-56">
        <div
          className="absolute top-0.5 bottom-0.5 w-[calc(50%-2px)] rounded-md bg-white/10 transition-all duration-300 ease-out"
          style={{ left: value === 'ReadOnly' ? '2px' : 'calc(50% + 2px)' }}
        />
        <button
          type="button"
          onClick={() => onChange('ReadOnly')}
          className={`relative z-10 flex items-center justify-center gap-1.5 py-1.5 rounded-md text-xs font-medium transition-colors duration-200 ${
            value === 'ReadOnly' ? 'text-emerald-400' : 'text-white/30 hover:text-white/50'
          }`}
        >
          <Search className="w-3 h-3" />
          Read-Only
        </button>
        <button
          type="button"
          onClick={() => onChange('Admin')}
          className={`relative z-10 flex items-center justify-center gap-1.5 py-1.5 rounded-md text-xs font-medium transition-colors duration-200 ${
            value === 'Admin' ? 'text-amber-400' : 'text-white/30 hover:text-white/50'
          }`}
        >
          <ShieldAlert className="w-3 h-3" />
          Admin
        </button>
      </div>
      <span className={`text-xs transition-colors duration-200 ${value === 'Admin' ? 'text-amber-400/70' : 'text-white/30'}`}>
        {value === 'Admin' ? 'Full access' : 'Observation only'}
      </span>
    </div>
  );
}

function CloudWatchAlertToggle() {
  const { toast } = useToast();
  const [toggling, setToggling] = React.useState(false);
  const [copySuccess, setCopySuccess] = React.useState(false);

  const { data: statusData, isLoading: loading } = useQuery<{ connected: boolean }>(
    '/api/proxy/aws/cloudwatch/status',
    jsonFetcher,
    {
      staleTime: 10_000,
      revalidateOnFocus: true,
      revalidateOnEvents: ['cloudwatchStateChanged'],
    },
  );

  const enabled = statusData?.connected ?? false;

  const { data: webhookData, error: webhookError, isLoading: webhookLoading } = useQuery<{ webhookUrl?: string }>(
    enabled ? '/api/proxy/aws/cloudwatch/webhook-url' : null,
    jsonFetcher,
    {
      staleTime: 60_000,
      revalidateOnEvents: ['cloudwatchStateChanged'],
    },
  );

  const webhookUrl = webhookData?.webhookUrl ?? null;
  // jsonFetcher puts the status in the message: "<url> 403 Forbidden".
  const webhookForbidden = !!webhookError && / 403( |$)/.test(webhookError.message);
  const webhookNoKey = !!webhookError && / 503( |$)/.test(webhookError.message);

  const handleToggle = async (checked: boolean) => {
    setToggling(true);
    try {
      if (checked) {
        const res = await fetchR('/api/proxy/aws/cloudwatch/connect', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to connect');
      } else {
        const res = await fetchR('/api/proxy/aws/cloudwatch/disconnect', { method: 'POST' });
        if (!res.ok) throw new Error('Failed to disconnect');
      }
      queryClient.invalidate('/api/proxy/aws/cloudwatch/status', jsonFetcher);
      globalThis.dispatchEvent(new Event('cloudwatchStateChanged'));
    } catch {
      toast({ title: 'Failed to update CloudWatch settings.', variant: 'destructive' });
    } finally {
      setToggling(false);
    }
  };

  const handleCopy = () => {
    if (!webhookUrl) return;
    copyToClipboard(webhookUrl);
    setCopySuccess(true);
    setTimeout(() => setCopySuccess(false), 2000);
  };

  return (
    <div className="space-y-3 bg-white/5 border border-white/10 rounded-lg p-4">
      <div className="flex items-center justify-between">
        <div>
          <p className="text-sm font-medium text-white/70">CloudWatch Alerts</p>
          <p className="text-xs text-white/40 mt-0.5">Receive CloudWatch alarm notifications via SNS webhook</p>
        </div>
        {loading ? (
          <Loader2 className="w-4 h-4 animate-spin text-white/30" />
        ) : (
          <Switch
            checked={enabled}
            onCheckedChange={handleToggle}
            disabled={toggling}
            className="data-[state=checked]:bg-emerald-500"
          />
        )}
      </div>

      {enabled && (
        <div className="space-y-2 pt-2 border-t border-white/10">
          <div className="rounded-lg bg-card text-card-foreground">
            <AlertThreadReplyToggle source="cloudwatch" />
          </div>
          {webhookForbidden && (
            <p className="text-xs text-white/50">Only editors and admins can see the webhook URL.</p>
          )}
          {webhookUrl && (
            <>
              <p className="text-xs text-white/50">SNS subscription endpoint</p>
              <div className="flex gap-2 items-center">
                <code className="flex-1 bg-black/40 border border-white/10 rounded px-3 py-2 text-xs text-white/70 font-mono truncate">
                  {webhookUrl}
                </code>
                <Button
                  variant="outline"
                  size="icon"
                  onClick={handleCopy}
                  className="border-white/10 hover:bg-white/5 text-white/70 h-8 w-8 shrink-0"
                >
                  {copySuccess ? <CheckCircle className="w-3 h-3 text-green-400" /> : <Copy className="w-3 h-3" />}
                </Button>
              </div>
              <p className="text-xs text-white/30">
                Create an SNS HTTPS subscription pointing at this URL, then attach that topic to your CloudWatch alarms.
              </p>
              {/* Step-by-step setup guide */}
              <div className="bg-black/20 border border-white/5 rounded-lg p-3 mt-2 space-y-2">
                <p className="text-xs font-medium text-white/60">
                  How to connect CloudWatch alarms via SNS
                </p>
                <ol className="space-y-2 text-xs text-white/50 list-decimal list-inside">
                  <li>
                    In the <strong className="text-white/70">AWS Console</strong>, go to{" "}
                    <strong className="text-white/70">Amazon SNS → Topics</strong> and
                    create a new <strong className="text-white/70">Standard</strong> topic
                    (e.g. <code className="bg-black/50 px-1 rounded">aurora-cloudwatch-alerts</code>).
                  </li>
                  <li>
                    Open the topic and click{" "}
                    <strong className="text-white/70">Create subscription</strong>. Set
                    Protocol to <strong className="text-white/70">HTTPS</strong> and paste
                    the URL above as the Endpoint. Aurora will automatically confirm the
                    subscription.
                  </li>
                  <li>
                    Go to{" "}
                    <strong className="text-white/70">CloudWatch → Alarms</strong>, edit
                    each alarm you want to monitor. Under{" "}
                    <strong className="text-white/70">Notification</strong>, add an action
                    to send to the SNS topic you created — do this for{" "}
                    <em>In alarm</em>, <em>OK</em>, and{" "}
                    <em>Insufficient data</em> states.
                  </li>
                  <li>
                    Save the alarm. When it next transitions to{" "}
                    <strong className="text-white/70">ALARM</strong> state, Aurora will
                    receive the alert and start an RCA investigation automatically.
                  </li>
                </ol>
                <p className="text-[10px] text-white/30 pt-1">
                  Aurora automatically confirms the SNS subscription when AWS first sends
                  the <code className="bg-black/30 px-0.5 rounded">SubscriptionConfirmation</code>{" "}
                  request — no manual action needed.
                </p>
              </div>
            </>
          )}
          {!webhookUrl && !webhookForbidden && (
            <>
              {webhookError && (
                <p className="text-xs text-red-400">
                  {webhookNoKey
                    ? 'No webhook URL: FLASK_SECRET_KEY may not be set on the Aurora server. Alerts cannot be connected until it is.'
                    : 'Could not load the webhook URL.'}
                </p>
              )}
              <button
                onClick={() => queryClient.invalidate('/api/proxy/aws/cloudwatch/webhook-url', jsonFetcher)}
                disabled={webhookLoading}
                className="flex items-center gap-1.5 text-xs text-white/50 hover:text-white disabled:opacity-50"
              >
                {webhookLoading && <Loader2 className="w-3 h-3 animate-spin" />}
                {webhookLoading ? 'Loading…' : 'Show webhook URL'}
              </button>
            </>
          )}
        </div>
      )}
    </div>
  );
}

export default function AWSOnboardingPage() {
  const router = useRouter();
  const { toast } = useToast();
  const [userId, setUserId] = useState<string | null>(null);
  const [workspaceId, setWorkspaceId] = useState<string | null>(null);
  const [onboardingData, setOnboardingData] = useState<OnboardingData | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [isSettingRole, setIsSettingRole] = useState(false);
  const [copySuccess, setCopySuccess] = useState<Record<string, boolean>>({});
  const [isDisconnecting, setIsDisconnecting] = useState(false);
  const [roleArn, setRoleArn] = useState('');
  const [isConfigured, setIsConfigured] = useState(false);
  const [credentialsConfigured, setCredentialsConfigured] = useState<boolean | null>(null);
  const [connectedAccounts, setConnectedAccounts] = useState<ConnectedAccount[]>([]);
  const [bulkInput, setBulkInput] = useState('');
  const [isBulkRegistering, setIsBulkRegistering] = useState(false);
  const [bulkResults, setBulkResults] = useState<BulkResult[] | null>(null);
  const [isDownloadingCfn, setIsDownloadingCfn] = useState(false);
  const [showBulkForm, setShowBulkForm] = useState(false);
  const [addAccountId, setAddAccountId] = useState('');
  const [isAddingAccount, setIsAddingAccount] = useState(false);
  const [disconnectTarget, setDisconnectTarget] = useState<string | 'all' | null>(null);
  const [roleType, setRoleType] = useState<'ReadOnly' | 'Admin'>('ReadOnly');
  const [cfnBaseData, setCfnBaseData] = useState<{ auroraAccountId: string; externalId: string; region: string; templateUrl: string } | null>(null);
  const [stackSetsCommand, setStackSetsCommand] = useState<string | null>(null);
  const [inactiveAccounts, setInactiveAccounts] = useState<ConnectedAccount[]>([]);
  const [reconnectingId, setReconnectingId] = useState<string | null>(null);
  const [setupMethod, setSetupMethod] = useState<'manual' | 'cloudformation'>('manual');

  // Auto-set connected flag when configured
  useEffect(() => {
    if (isConfigured) {
      localStorage.setItem('isAWSConnected', 'true');
      localStorage.setItem('cloudProvider', 'aws');
      localStorage.setItem('isAWSFetched', 'false');
    }
  }, [isConfigured]);

  // Check AWS credentials on component mount
  useEffect(() => {
    const checkCredentials = async () => {
      try {
        const response = await fetch(`/api/proxy/aws/env/check`, {
          method: 'GET',
        });
        if (response.ok) {
          const data = await response.json();
          setCredentialsConfigured(data.configured);
        }
      } catch (err) {
        console.error("Failed to check AWS credentials:", err);
      }
    };
    checkCredentials();
  }, []);

  // Fetch user ID on component mount
  useEffect(() => {
    const fetchUserId = async () => {
      try {
        const response = await fetch("/api/getUserId");
        const data = await response.json();
        if (data.userId) {
          setUserId(data.userId);
        } else {
          setError("Unable to get user ID. Please log in again.");
        }
      } catch (err) {
        console.error("Failed to get userId:", err);
        setError("Failed to authenticate. Please try again.");
      }
    };
    fetchUserId();
  }, []);

  const fetchOnboardingData = useCallback(async () => {
    if (!userId) return;

    setIsLoading(true);
    setError(null);

    try {
      // First, get or create workspace for the user
      const workspaceResponse = await fetch(
        `/api/proxy/users/${userId}/workspaces`,
        {
          method: 'GET',
          headers: {
            'Content-Type': 'application/json',
          },
        }
      );

      if (!workspaceResponse.ok) {
        const errorText = await workspaceResponse.text();
        throw new Error(`Failed to get workspace: ${workspaceResponse.status} - ${errorText}`);
      }

      const workspaceData = await workspaceResponse.json();
      let workspace = workspaceData.workspaces?.[0];
      
      // If no workspace exists, create one
      if (!workspace) {
        const createResponse = await fetch(
          `/api/proxy/users/${userId}/workspaces`,
          {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
            },
            body: JSON.stringify({ name: 'default' }),
          }
        );

        if (!createResponse.ok) {
          const errorText = await createResponse.text();
          throw new Error(`Failed to create workspace: ${createResponse.status} - ${errorText}`);
        }

        workspace = await createResponse.json();
      }

      setWorkspaceId(workspace.id);

      // Fetch onboarding info for this workspace
      const response = await fetch(
        `/api/proxy/workspaces/${workspace.id}/aws/links`,
        {
          method: 'GET',
          headers: {
            'Content-Type': 'application/json',
          },
        }
      );

      if (!response.ok) {
        const errorText = await response.text();
        throw new Error(`Failed to fetch onboarding data: ${response.status} - ${errorText}`);
      }

      const data: OnboardingData = await response.json();
      setOnboardingData(data);

      // Check if already configured
      if (data.status === 'fully_configured' || data.roleArn) {
        setIsConfigured(true);
        setRoleArn(data.roleArn || '');
      }

    } catch (err) {
      console.error("Failed to fetch onboarding data:", err);
      setError("Failed to load onboarding data. Please try again.");
    } finally {
      setIsLoading(false);
    }
  }, [userId]);

  // Fetch onboarding data when userId is available
  useEffect(() => {
    if (userId) {
      fetchOnboardingData();
    }
  }, [userId, fetchOnboardingData]);

  const handleSetRole = async () => {
    if (!roleArn || !workspaceId || !userId) {
      setError("Please enter a role ARN");
      return;
    }

    setIsSettingRole(true);
    setError(null);

    try {
      const response = await fetch(
        `/api/proxy/workspaces/${workspaceId}/aws/role`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ roleArn }),
        }
      );

      if (!response.ok) {
        let errorMessage = `Failed to set role: ${response.status}`;
        try {
          const errorData = await response.json();
          if (errorData.message) {
            errorMessage = errorData.message;
          } else if (errorData.error) {
            errorMessage = errorData.error;
          }
        } catch (parseError) {
          console.error("Could not parse error response:", parseError);
        }
        throw new Error(errorMessage);
      }

      await fetchOnboardingData();
      setIsConfigured(true);
      localStorage.setItem("aurora_graph_discovery_trigger", "1");
      globalThis.dispatchEvent(new CustomEvent('providerStateChanged'));

    } catch (err) {
      console.error("Failed to set role:", err);
      setError(err instanceof Error ? err.message : "Failed to save role ARN. Please try again.");
    } finally {
      setIsSettingRole(false);
    }
  };

  const handleDisconnect = async () => {
    if (!workspaceId || !userId) return;
    setIsDisconnecting(true);
    try {
      const response = await fetch(
        `/api/proxy/workspaces/${workspaceId}/aws/cleanup`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
        }
      );
      if (!response.ok) throw new Error('Failed to disconnect AWS');
      // Reset local flags
      localStorage.removeItem('isAWSConnected');
      localStorage.removeItem('cloudProvider');
      localStorage.removeItem('isAWSFetched');
      // Notify other components to refresh (chat bar, connectors page, etc.)
      if (typeof window !== 'undefined') {
        globalThis.dispatchEvent(new CustomEvent('providerStateChanged'));
      }
      // Refresh onboarding data
      await fetchOnboardingData();
      setIsConfigured(false);
      setRoleArn('');
    } catch (err) {
      console.error('Disconnect error:', err);
      setError('Failed to disconnect AWS.');
    } finally {
      setIsDisconnecting(false);
    }
  };

  const handleComplete = () => {
    router.push('/connectors');
  };

  const fetchConnectedAccounts = useCallback(async () => {
    if (!workspaceId) return;
    try {
      const res = await fetch(`/api/proxy/workspaces/${workspaceId}/aws/accounts`, {
      });
      if (res.ok) {
        const data = await res.json();
        setConnectedAccounts(data.accounts || []);
      }
    } catch (err) {
      console.error('Failed to fetch connected accounts:', err);
    }
  }, [workspaceId]);

  const fetchQuickCreateData = useCallback(async (rt: 'ReadOnly' | 'Admin' = 'ReadOnly') => {
    if (!workspaceId) return;
    try {
      const res = await fetch(`/api/proxy/workspaces/${workspaceId}/aws/cfn-quickcreate?roleType=${rt}&_t=${Date.now()}`, {
      });
      if (res.ok) {
        const data = await res.json();
        setCfnBaseData({
          auroraAccountId: data.auroraAccountId,
          externalId: data.externalId,
          region: data.region || 'us-east-1',
          templateUrl: data.templateUrl || '',
        });
        setStackSetsCommand(data.stackSetsCommand || null);
      }
    } catch (err) {
      console.error('Failed to fetch quick-create data:', err);
    }
  }, [workspaceId]);

  const fetchInactiveAccounts = useCallback(async () => {
    if (!workspaceId) return;
    try {
      const res = await fetch(`/api/proxy/workspaces/${workspaceId}/aws/accounts/inactive`, {
      });
      if (res.ok) {
        const data = await res.json();
        setInactiveAccounts(data.accounts || []);
      }
    } catch (err) {
      console.error('Failed to fetch inactive accounts:', err);
    }
  }, [workspaceId]);

  const buildQuickCreateUrl = useCallback(() => {
    if (!cfnBaseData) return null;
    const { auroraAccountId, externalId, region, templateUrl } = cfnBaseData;
    if (!templateUrl) return null;
    const suffix = Math.random().toString(36).slice(2, 8);
    const params = new URLSearchParams({
      stackName: `aurora-role-${suffix}`,
      templateURL: templateUrl,
      param_AuroraAccountId: auroraAccountId,
      param_ExternalId: externalId,
      param_RoleType: roleType,
    });
    return `https://${region}.console.aws.amazon.com/cloudformation/home?region=${region}#/stacks/quickcreate?${params.toString()}`;
  }, [cfnBaseData, roleType]);

  useEffect(() => {
    if (workspaceId && userId) {
      fetchQuickCreateData(roleType);
      fetchInactiveAccounts();
      if (isConfigured) {
        fetchConnectedAccounts();
      }
    }
  }, [workspaceId, userId, isConfigured, roleType, fetchConnectedAccounts, fetchQuickCreateData, fetchInactiveAccounts]);

  const handleReconnect = async (accountId: string) => {
    if (!workspaceId || !userId) return;
    setReconnectingId(accountId);
    setError(null);
    try {
      const res = await fetch(`/api/proxy/workspaces/${workspaceId}/aws/accounts/${accountId}/reconnect`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        const isRoleGone = res.status === 400 && /role.*deleted|trust policy/i.test(data.error || '');
        if (isRoleGone) {
          await fetch(`/api/proxy/workspaces/${workspaceId}/aws/accounts/${accountId}`, {
            method: 'DELETE',
          }).catch(() => {});
          setInactiveAccounts(prev => prev.filter(a => a.account_id !== accountId));
          toast({
            title: 'Role no longer exists',
            description: `The IAM role for account ${accountId} was deleted. Re-deploy it via the Quick-Create link.`,
            variant: 'destructive',
          });
        } else {
          toast({
            title: 'Reconnect failed',
            description: data.error || 'Temporary error — please try again.',
            variant: 'destructive',
          });
        }
        return;
      }
      setIsConfigured(true);
      localStorage.setItem('isAWSConnected', 'true');
      localStorage.setItem('cloudProvider', 'aws');
      await fetchConnectedAccounts();
      await fetchInactiveAccounts();
      globalThis.dispatchEvent(new CustomEvent('providerStateChanged'));
    } catch (err) {
      console.error('Reconnect error:', err);
      setError('Failed to reconnect. Check your network connection and try again.');
    } finally {
      setReconnectingId(null);
    }
  };

  const handleDownloadCfnTemplate = async () => {
    if (!workspaceId || !userId) return;
    setIsDownloadingCfn(true);
    try {
      const res = await fetch(`/api/proxy/workspaces/${workspaceId}/aws/cfn-template?format=raw&roleType=${roleType}`, {
      });
      if (!res.ok) throw new Error('Failed to download template');
      const blob = await res.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'aurora-cross-account-role.yaml';
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.URL.revokeObjectURL(url);
    } catch (err) {
      console.error('CFN download error:', err);
      setError('Failed to download CloudFormation template.');
    } finally {
      setIsDownloadingCfn(false);
    }
  };

  const handleBulkRegister = async () => {
    if (!workspaceId || !userId || !bulkInput.trim()) return;
    setIsBulkRegistering(true);
    setBulkResults(null);
    setError(null);

    try {
      const lines = bulkInput.trim().split('\n').filter(l => l.trim());
      const accounts = lines.map(line => {
        const parts = line.split(',').map(p => p.trim());
        const accountId = parts[0];
        const region = parts[1] || 'us-east-1';
        const roleName = parts[2] || (roleType === 'Admin' ? 'AuroraAdminRole' : 'AuroraReadOnlyRole');
        return {
          accountId,
          roleArn: `arn:aws:iam::${accountId}:role/${roleName}`,
          region,
        };
      });

      const res = await fetch(`/api/proxy/workspaces/${workspaceId}/aws/accounts/bulk`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ accounts }),
      });

      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(errData.error || `Bulk register failed: ${res.status}`);
      }

      const data = await res.json();
      setBulkResults(data.results || []);
      await fetchConnectedAccounts();

      if (data.succeeded > 0) {
        setIsConfigured(true);
        localStorage.setItem('isAWSConnected', 'true');
        localStorage.setItem('cloudProvider', 'aws');
        globalThis.dispatchEvent(new CustomEvent('providerStateChanged'));
      }
    } catch (err) {
      console.error('Bulk register error:', err);
      setError(err instanceof Error ? err.message : 'Bulk registration failed.');
    } finally {
      setIsBulkRegistering(false);
    }
  };

  const handleDeleteAccount = async (accountId: string) => {
    if (!workspaceId || !userId) return;
    try {
      const res = await fetch(`/api/proxy/workspaces/${workspaceId}/aws/accounts/${accountId}`, {
        method: 'DELETE',
      });
      if (!res.ok) throw new Error('Delete failed');
      await Promise.all([fetchConnectedAccounts(), fetchInactiveAccounts()]);
      if (connectedAccounts.length <= 1) {
        setIsConfigured(false);
        localStorage.removeItem('isAWSConnected');
        localStorage.removeItem('cloudProvider');
        localStorage.removeItem('isAWSFetched');
      }
    } catch (err) {
      console.error('Delete account error:', err);
      setError(`Failed to disconnect account ${accountId}.`);
    }
  };

  const handleAddSingleAccount = async () => {
    if (!workspaceId || !userId || !addAccountId.trim()) return;
    setIsAddingAccount(true);
    try {
      const arn = addAccountId.trim();
      const arnMatch = arn.match(/arn:aws:iam::(\d{12}):role\//);
      if (!arnMatch) {
        toast({ title: 'Invalid Role ARN', description: 'Expected format: arn:aws:iam::123456789012:role/RoleName', variant: 'destructive' });
        return;
      }
      const accountId = arnMatch[1];
      if (connectedAccounts.some(a => a.account_id === accountId)) {
        toast({ title: 'Already connected', description: `Account ${accountId} is already connected.`, variant: 'destructive' });
        return;
      }
      const res = await fetch(`/api/proxy/workspaces/${workspaceId}/aws/accounts/bulk`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ accounts: [{ accountId, roleArn: arn, region: 'us-east-1' }] }),
      });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        toast({ title: 'Registration failed', description: data.error || 'Failed to register account.', variant: 'destructive' });
        return;
      }
      const data = await res.json();
      const result = data.results?.[0];
      if (result && !result.success) {
        toast({ title: 'Role assumption failed', description: result.error || 'Deploy the IAM role first.', variant: 'destructive' });
        return;
      }
      setAddAccountId('');
      toast({ title: 'Account connected', description: `Account ${accountId} registered successfully.` });
      await fetchConnectedAccounts();
    } catch (err) {
      console.error('Add account error:', err);
      toast({ title: 'Error', description: 'Failed to register account.', variant: 'destructive' });
    } finally {
      setIsAddingAccount(false);
    }
  };

  const handleCopy = (text: string, key: string = 'default') => {
    copyToClipboard(text);
    setCopySuccess(prev => ({ ...prev, [key]: true }));
    setTimeout(() => setCopySuccess(prev => ({ ...prev, [key]: false })), 2000);
  };

  if (isLoading) {
    return (
      <ConnectorAuthGuard connectorName="AWS">
        <div className="min-h-screen bg-black flex items-center justify-center">
          <div className="text-center">
            <Loader2 className="w-12 h-12 animate-spin mx-auto mb-6 text-blue-400" />
            <p className="text-slate-300 text-lg">Loading AWS onboarding...</p>
          </div>
        </div>
      </ConnectorAuthGuard>
    );
  }

  if (credentialsConfigured === false) {
    return (
      <ConnectorAuthGuard connectorName="AWS">
        <div className="min-h-screen bg-black flex items-center justify-center p-4 sm:p-6">
        <Card className="w-full max-w-2xl bg-black border-white/10 overflow-hidden">
          <CardHeader className="pb-4">
            <CardTitle className="text-white flex items-center space-x-2 text-lg sm:text-xl">
              <AlertCircle className="w-5 h-5 flex-shrink-0" />
              <span className="break-words">AWS Credentials Not Configured</span>
            </CardTitle>
            <CardDescription className="text-white/50 mt-2 text-sm">
              Aurora needs AWS credentials to connect to your AWS account. See the documentation for setup instructions.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 overflow-x-hidden">
            <div className="bg-white/5 rounded-lg p-4 border border-white/10 space-y-3 text-sm text-white/70">
              <div className="break-words">
                <p className="text-white/90 font-medium mb-1">1. Create an IAM user with this policy:</p>
                <div className="relative mt-2">
                  <pre className="bg-black/50 p-3 pr-10 rounded border border-white/10 text-xs overflow-x-auto whitespace-pre-wrap break-all">
{JSON.stringify({
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["sts:AssumeRole"],
      "Resource": "*"
    }
  ]
}, null, 2)}
                  </pre>
                  <Button
                    variant="outline"
                    size="icon"
                    onClick={() => handleCopy(JSON.stringify({
                      "Version": "2012-10-17",
                      "Statement": [
                        {
                          "Effect": "Allow",
                          "Action": ["sts:AssumeRole"],
                          "Resource": "*"
                        }
                      ]
                    }, null, 2), 'iamPolicy')}
                    className="absolute top-2 right-2 h-6 w-6 border-white/10 hover:bg-white/5 text-white/70"
                  >
                    {copySuccess['iamPolicy'] ? <CheckCircle className="w-3 h-3" /> : <Copy className="w-3 h-3" />}
                  </Button>
                </div>
              </div>

              <div className="break-words">
                <p className="text-white/90 font-medium mb-1">2. Create access keys in AWS Console</p>
                <p className="text-white/60 text-xs">Copy the Access key ID and Secret access key</p>
              </div>

              <div className="break-words">
                <p className="text-white/90 font-medium mb-1">3. Add to <code className="bg-black/50 px-1 py-0.5 rounded text-xs">.env</code>:</p>
                <pre className="bg-black/50 p-3 rounded border border-white/10 text-xs mt-2 overflow-x-auto whitespace-pre break-all">{`AWS_ACCESS_KEY_ID=your-access-key-id
AWS_SECRET_ACCESS_KEY=your-secret-access-key
AWS_DEFAULT_REGION=us-east-1`}</pre>
              </div>

              <div className="break-words">
                <p className="text-white/90 font-medium mb-1">4. Rebuild and restart:</p>
                <pre className="bg-black/50 p-3 rounded border border-white/10 text-xs mt-2 overflow-x-auto whitespace-pre break-all">{`make down
make dev-build
make dev`}</pre>
              </div>
            </div>

            <div className="flex flex-col sm:flex-row gap-3">
              <Button
                onClick={() => {
                  fetch(`/api/proxy/aws/env/check`, {
                    method: 'GET',
                  })
                    .then(res => res.json())
                    .then(data => {
                      setCredentialsConfigured(data.configured);
                      if (data.configured) {
                        window.location.reload();
                      }
                    });
                }}
                className="flex-1 bg-white text-black hover:bg-white/90"
              >
                Check Again
              </Button>
              <Button
                variant="outline"
                onClick={() => router.push('/connectors')}
                className="border-white/10 hover:bg-white/5 text-white/70"
              >
                Back to Connectors
              </Button>
            </div>

            <div className="text-center pt-2 border-t border-white/10">
              <p className="text-xs text-white/40 break-words">
                Full documentation:{' '}
                <a
                  href="https://github.com/arvo-ai/aurora/blob/main/server/connectors/aws_connector/README.md"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-white/60 hover:text-white underline break-all"
                >
                  README
                </a>
              </p>
            </div>
          </CardContent>
        </Card>
      </div>
      </ConnectorAuthGuard>
    );
  }

  if (onboardingData && !onboardingData.auroraAccountId && !isConfigured) {
    return (
      <ConnectorAuthGuard connectorName="AWS">
        <div className="min-h-screen bg-black flex items-center justify-center p-4 sm:p-6">
        <Card className="w-full max-w-2xl bg-black border-white/10 overflow-hidden">
          <CardHeader className="pb-4">
            <CardTitle className="text-white flex items-center space-x-2 text-lg sm:text-xl">
              <AlertCircle className="w-5 h-5 flex-shrink-0 text-yellow-400" />
              <span className="break-words">AWS Credentials Issue</span>
            </CardTitle>
            <CardDescription className="text-white/50 mt-2 text-sm">
              Aurora detected your AWS credentials, but couldn't verify them with AWS.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 overflow-x-hidden">
            <Alert className="bg-yellow-500/10 border-yellow-500/20">
              <AlertCircle className="h-4 w-4 text-yellow-400" />
              <AlertDescription className="text-sm text-yellow-400">
                <strong>Configuration Issue:</strong> Your AWS credentials are set in the .env file, but Aurora couldn't retrieve your AWS account ID. This usually means the credentials are invalid, expired, or don't have the required permissions.
              </AlertDescription>
            </Alert>

            <div className="bg-white/5 rounded-lg p-4 border border-white/10 space-y-3 text-sm text-white/70">
              <p className="text-white/90 font-medium">Please verify:</p>
              <ul className="list-disc list-inside space-y-2 text-white/60 text-xs">
                <li>Your <code className="bg-black/50 px-1 py-0.5 rounded">AWS_ACCESS_KEY_ID</code> is correct</li>
                <li>Your <code className="bg-black/50 px-1 py-0.5 rounded">AWS_SECRET_ACCESS_KEY</code> is correct</li>
                <li>The credentials haven't expired or been rotated</li>
                <li>The IAM user has the <code className="bg-black/50 px-1 py-0.5 rounded">sts:AssumeRole</code> permission</li>
              </ul>

              <div className="pt-3 border-t border-white/10">
                <p className="text-white/90 font-medium mb-2">After fixing credentials:</p>
                <pre className="bg-black/50 p-3 rounded border border-white/10 text-xs overflow-x-auto whitespace-pre break-all">{`make down
make dev-build
make dev`}</pre>
              </div>
            </div>

            <div className="flex flex-col sm:flex-row gap-3">
              <Button
                onClick={() => window.location.reload()}
                className="flex-1 bg-white text-black hover:bg-white/90"
              >
                Check Again
              </Button>
              <Button
                variant="outline"
                onClick={() => router.push('/connectors')}
                className="border-white/10 hover:bg-white/5 text-white/70"
              >
                Back to Connectors
              </Button>
            </div>
          </CardContent>
        </Card>
      </div>
      </ConnectorAuthGuard>
    );
  }

  if (error && !isConfigured) {
    const formattedError = formatAWSErrorMessage(error);
    return (
      <ConnectorAuthGuard connectorName="AWS">
        <div className="min-h-screen bg-black flex items-center justify-center p-6">
        <Card className="w-full max-w-2xl bg-slate-900 border-slate-700">
          <CardHeader>
            <CardTitle className="text-red-400 flex items-center space-x-2">
              <AlertCircle className="w-5 h-5" />
              <span>{formattedError.title}</span>
            </CardTitle>
          </CardHeader>
          <CardContent>
            {formattedError.isDetailed ? (
              <div className="space-y-4">
                <div className="bg-slate-800 rounded-lg p-4 border border-slate-700">
                  <pre className="text-slate-300 text-sm whitespace-pre-wrap font-mono leading-relaxed">
                    {formattedError.description}
                  </pre>
                </div>
                <div className="text-slate-400 text-sm space-y-2">
                  <p>Need help? Check the AWS IAM console to verify your trust policy configuration.</p>
                  <Alert className="bg-blue-500/10 border-blue-500/20">
                    <Info className="h-4 w-4 text-blue-400" />
                    <AlertDescription className="text-xs text-blue-400">
                      <strong>Propagation Delay:</strong> If you just updated the trust policy, AWS changes can take up to <strong>5 minutes</strong> to propagate. Please wait a few minutes and try again.
                    </AlertDescription>
                  </Alert>
                </div>
              </div>
            ) : (
              <p className="text-slate-300 mb-6">{formattedError.description}</p>
            )}
            <Button 
              onClick={() => {
                setError(null);
                  fetchOnboardingData();
              }} 
              className="w-full bg-blue-600 hover:bg-blue-700 text-white mt-6"
            >
              Try Again
            </Button>
          </CardContent>
        </Card>
      </div>
      </ConnectorAuthGuard>
    );
  }

  if (!onboardingData) {
    return (
      <ConnectorAuthGuard connectorName="AWS">
        <div className="min-h-screen bg-black flex items-center justify-center">
          <p className="text-slate-400">No onboarding data available.</p>
        </div>
      </ConnectorAuthGuard>
    );
  }

  const trustPolicyJson = JSON.stringify({
    "Version": "2012-10-17",
    "Statement": [{
      "Effect": "Allow",
      "Principal": { "AWS": `arn:aws:iam::${onboardingData.auroraAccountId}:root` },
      "Action": "sts:AssumeRole",
      "Condition": { "StringEquals": { "sts:ExternalId": onboardingData.externalId } }
    }]
  }, null, 2);

  const methodToggle = (
    <div className="relative grid grid-cols-2 bg-white/5 border border-white/10 rounded-lg p-0.5">
      <div
        className="absolute top-0.5 bottom-0.5 w-[calc(50%-2px)] rounded-md bg-white/10 transition-all duration-300 ease-out"
        style={{ left: setupMethod === 'manual' ? '2px' : 'calc(50% + 2px)' }}
      />
      <button
        type="button"
        onClick={() => setSetupMethod('manual')}
        className={`relative z-10 flex items-center justify-center gap-1.5 py-2 rounded-md text-xs font-medium transition-colors duration-200 ${
          setupMethod === 'manual' ? 'text-white' : 'text-white/30 hover:text-white/50'
        }`}
      >
        Manual Setup
      </button>
      <button
        type="button"
        onClick={() => setSetupMethod('cloudformation')}
        className={`relative z-10 flex items-center justify-center gap-1.5 py-2 rounded-md text-xs font-medium transition-colors duration-200 ${
          setupMethod === 'cloudformation' ? 'text-white' : 'text-white/30 hover:text-white/50'
        }`}
      >
        <Cloud className="w-3 h-3" />
        CloudFormation
      </button>
    </div>
  );

  return (
    <ConnectorAuthGuard connectorName="AWS">
      <div className="min-h-screen bg-black flex flex-col items-center justify-center p-6">
      <div className="w-full max-w-4xl space-y-8">
        {/* Header */}
        <div className="text-center space-y-3">
          <h1 className="text-4xl font-bold text-white tracking-tight">AWS Security Onboarding</h1>
          <p className="text-white/50 max-w-xl mx-auto">
            Connect your AWS account using IAM role with STS AssumeRole.
          </p>
        </div>

        {/* Already Configured */}
        {isConfigured ? (
          <Card className="bg-black border-white/10">
            <CardHeader>
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-4">
                  <img src="/aws.ico" alt="AWS" className="h-12 w-12" />
                  <div>
                    <CardTitle className="flex items-center gap-3 text-white text-2xl">
                      <CheckCircle className="w-7 h-7 text-green-500" /> Setup Complete
                    </CardTitle>
                    <CardDescription className="text-white/50 mt-2">
                      {connectedAccounts.length > 1
                        ? `${connectedAccounts.length} AWS accounts connected`
                        : 'Your AWS account is now securely connected'}
                    </CardDescription>
                  </div>
                </div>
                <Button variant="ghost" onClick={() => setDisconnectTarget('all')} disabled={isDisconnecting} className="text-white/50 hover:text-white hover:bg-white/5">
                  {isDisconnecting ? <Loader2 className="w-4 h-4 animate-spin" /> : 'Disconnect All'}
                </Button>
              </div>
            </CardHeader>
            <CardContent className="space-y-6">
              {/* Connected Accounts Table */}
              {connectedAccounts.length > 0 && (
                <div className="space-y-3">
                  <p className="text-sm font-medium text-white/70">Connected Accounts</p>
                  <div className="border border-white/10 rounded-lg overflow-hidden">
                    <table className="w-full text-sm">
                      <thead>
                        <tr className="bg-white/5 text-white/50 text-xs">
                          <th className="text-left px-4 py-2">Account ID</th>
                          <th className="text-left px-4 py-2">Region</th>
                          <th className="text-left px-4 py-2">Role</th>
                          <th className="text-left px-4 py-2">Verified</th>
                          <th className="px-4 py-2"></th>
                        </tr>
                      </thead>
                      <tbody>
                        {connectedAccounts.map((acct) => (
                          <tr key={acct.account_id} className="border-t border-white/5 text-white/70">
                            <td className="px-4 py-2 font-mono text-xs">{acct.account_id}</td>
                            <td className="px-4 py-2 text-xs">{acct.region || 'us-east-1'}</td>
                            <td className="px-4 py-2 text-xs">
                              <a
                                href={`https://console.aws.amazon.com/iam/home?region=${acct.region || 'us-east-1'}#/roles/details/${acct.role_arn.split('/').pop()}`}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="text-blue-400 hover:text-blue-300 hover:underline font-mono"
                                title={acct.role_arn}
                              >
                                {acct.role_arn.split('/').pop()}
                              </a>
                            </td>
                            <td className="px-4 py-2 text-xs">{acct.last_verified_at ? new Date(acct.last_verified_at).toLocaleDateString() : '-'}</td>
                            <td className="px-4 py-2 text-right">
                              <Button variant="ghost" size="icon" onClick={() => setDisconnectTarget(acct.account_id)} className="h-7 w-7 text-white/30 hover:text-red-400 hover:bg-white/5">
                                <Trash2 className="w-3.5 h-3.5" />
                              </Button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {/* Single account display fallback */}
              {connectedAccounts.length === 0 && onboardingData?.roleArn && (
                <div className="bg-white/5 border border-white/10 rounded-lg p-6 text-center space-y-2">
                  <p className="text-white/70">Aurora can now access your AWS account using secure STS AssumeRole</p>
                  <p className="text-white/50 text-sm font-mono mt-2">{onboardingData.roleArn}</p>
                </div>
              )}

              {/* Recently Disconnected -- Reconnect */}
              {inactiveAccounts.length > 0 && (
                <div className="space-y-3">
                  <p className="text-sm font-medium text-white/50">Recently Disconnected</p>
                  <p className="text-xs text-white/30">
                    The IAM roles still exist in these accounts. Reconnect below, or delete the CloudFormation stack in AWS to revoke access.
                  </p>
                  <div className="border border-white/5 rounded-lg overflow-hidden">
                    <table className="w-full text-sm">
                      <tbody>
                        {inactiveAccounts.map((acct) => (
                          <tr key={acct.account_id} className="border-t border-white/5 text-white/40">
                            <td className="px-4 py-2 font-mono text-xs">{acct.account_id}</td>
                            <td className="px-4 py-2 text-xs">{acct.region || 'us-east-1'}</td>
                            <td className="px-4 py-2 text-xs">
                              {acct.role_arn.split('/').pop()}
                            </td>
                            <td className="px-4 py-2 text-right">
                              <Button
                                variant="outline"
                                size="sm"
                                onClick={() => handleReconnect(acct.account_id)}
                                disabled={reconnectingId === acct.account_id}
                                className="border-white/10 hover:bg-white/5 text-white/60 text-xs h-7"
                              >
                                {reconnectingId === acct.account_id ? (
                                  <Loader2 className="w-3 h-3 animate-spin mr-1" />
                                ) : null}
                                Reconnect
                              </Button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {/* Add More Accounts */}
              <div className="space-y-3 bg-white/5 border border-white/10 rounded-lg p-4">
                <p className="text-sm font-medium text-white/70">Add More Accounts</p>

                <RoleTypeToggle value={roleType} onChange={setRoleType} />

                {/* Method toggle */}
                <div className="space-y-2">
                  <p className="text-xs text-white/50">1. Create the IAM role</p>
                  {methodToggle}
                </div>

                {setupMethod === 'manual' ? (
                  <div className="space-y-2">
                    <p className="text-xs text-white/40">
                      Create a role with this trust policy, then attach{' '}
                      <code className="bg-black/50 px-1 py-0.5 rounded text-white/50 text-[10px]">
                        {roleType === 'Admin' ? 'AdministratorAccess' : 'ReadOnlyAccess'}
                      </code>
                    </p>
                    <div className="flex gap-2 items-center">
                      <Input value={onboardingData.externalId} readOnly className="font-mono text-xs bg-black/50 text-white border-white/10 focus-visible:ring-white/20" />
                      <Button variant="outline" size="icon" onClick={() => handleCopy(onboardingData.externalId, 'externalId2')} className="border-white/10 hover:bg-white/5 text-white/70 h-8 w-8 shrink-0">
                        {copySuccess['externalId2'] ? <CheckCircle className="w-3 h-3" /> : <Copy className="w-3 h-3" />}
                      </Button>
                    </div>
                    <div className="relative">
                      <pre className="text-white text-[10px] whitespace-pre-wrap font-mono bg-black/30 p-2 pr-8 rounded border border-white/10">{trustPolicyJson}</pre>
                      <Button variant="outline" size="icon" onClick={() => handleCopy(trustPolicyJson, 'trustPolicy2')} className="absolute top-1.5 right-1.5 h-5 w-5 border-white/10 hover:bg-white/5 text-white/70">
                        {copySuccess['trustPolicy2'] ? <CheckCircle className="w-2.5 h-2.5" /> : <Copy className="w-2.5 h-2.5" />}
                      </Button>
                    </div>
                  </div>
                ) : (
                  <div className="space-y-2">
                    {cfnBaseData ? (
                      <Button onClick={() => { const url = buildQuickCreateUrl(); if (url) window.open(url, '_blank', 'noopener,noreferrer'); }} className="w-full bg-[#FF9900] text-black hover:bg-[#FF9900]/90 h-10 font-medium text-sm">
                        <Cloud className="w-4 h-4 mr-2" />
                        Deploy {roleType === 'Admin' ? 'Admin' : 'Read-Only'} Role in AWS Console
                      </Button>
                    ) : (
                      <p className="text-xs text-white/40">Loading Quick-Create link...</p>
                    )}
                    <p className="text-xs text-white/30">
                      Aurora hosts the template. Log into the target account, review the stack, and click Create.
                    </p>
                    <Button onClick={handleDownloadCfnTemplate} disabled={isDownloadingCfn} variant="outline" size="sm" className="border-white/10 hover:bg-white/5 text-white/70 text-xs w-full justify-start">
                      {isDownloadingCfn ? <Loader2 className="w-3 h-3 animate-spin mr-1.5" /> : <Download className="w-3 h-3 mr-1.5" />}
                      Or download the template YAML
                    </Button>
                  </div>
                )}

                {/* Step 2: Register */}
                <div className="space-y-1.5">
                  <p className="text-xs text-white/50">2. Paste the Role ARN</p>
                  <div className="flex gap-2">
                    <Input
                      placeholder={`arn:aws:iam::123456789012:role/${roleType === 'Admin' ? 'AuroraAdminRole' : 'AuroraReadOnlyRole'}`}
                      value={addAccountId}
                      onChange={(e) => setAddAccountId(e.target.value)}
                      className="bg-black/50 text-white border-white/10 font-mono text-xs focus-visible:ring-white/20 flex-1"
                    />
                    <Button
                      onClick={handleAddSingleAccount}
                      disabled={isAddingAccount || !addAccountId.trim()}
                      size="sm"
                      className="bg-white text-black hover:bg-white/90 text-xs shrink-0"
                    >
                      {isAddingAccount ? <Loader2 className="w-3 h-3 animate-spin" /> : 'Connect'}
                    </Button>
                  </div>
                </div>

                {/* Extra options */}
                <details className="group">
                  <summary className="text-xs text-white/30 cursor-pointer hover:text-white/50 select-none">
                    More: bulk register, StackSets
                  </summary>
                  <div className="mt-3 space-y-3 border-t border-white/5 pt-3">

                    {/* StackSets */}
                    {stackSetsCommand && (
                      <div className="space-y-1.5">
                        <p className="text-xs text-white/50">Deploy to all accounts via StackSets:</p>
                        <div className="relative">
                          <pre className="bg-black/50 p-3 pr-10 rounded border border-white/10 text-xs text-white/70 font-mono overflow-x-auto whitespace-pre">{stackSetsCommand}</pre>
                          <Button
                            variant="outline"
                            size="icon"
                            onClick={() => handleCopy(stackSetsCommand, 'stackSets')}
                            className="absolute top-2 right-2 h-6 w-6 border-white/10 hover:bg-white/5 text-white/70"
                          >
                            {copySuccess['stackSets'] ? <CheckCircle className="w-3 h-3" /> : <Copy className="w-3 h-3" />}
                          </Button>
                        </div>
                      </div>
                    )}

                    <Button onClick={() => setShowBulkForm(!showBulkForm)} variant="outline" size="sm" className="border-white/10 hover:bg-white/5 text-white/70 text-xs">
                      <Upload className="w-3 h-3 mr-1.5" />
                      {showBulkForm ? 'Hide Bulk Register' : 'Bulk Register'}
                    </Button>
                  </div>
                </details>
              </div>

              {/* Bulk Register Form */}
              {showBulkForm && (
                <div className="space-y-4 bg-white/5 border border-white/10 rounded-lg p-4">
                  <div className="space-y-2">
                    <p className="text-sm font-medium text-white/70">Bulk Register AWS Accounts</p>
                    <p className="text-xs text-white/40">
                      After deploying the CloudFormation template to your accounts, paste account IDs below.
                      One per line: <code className="bg-black/50 px-1 py-0.5 rounded">ACCOUNT_ID,REGION,ROLE_NAME</code> (region defaults to us-east-1 if omitted; specify the region where you deployed the stack)
                    </p>
                  </div>
                  <textarea
                    value={bulkInput}
                    onChange={(e) => setBulkInput(e.target.value)}
                    placeholder={"123456789012,us-east-1\n234567890123,eu-west-1\n345678901234"}
                    rows={6}
                    className="w-full bg-black/50 text-white border border-white/10 rounded-lg p-3 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-white/20 placeholder:text-white/20"
                  />
                  <Button onClick={handleBulkRegister} disabled={isBulkRegistering || !bulkInput.trim()} className="bg-white text-black hover:bg-white/90">
                    {isBulkRegistering ? (
                      <><Loader2 className="w-4 h-4 animate-spin mr-2" /> Registering...</>
                    ) : (
                      <><Upload className="w-4 h-4 mr-2" /> Register Accounts</>
                    )}
                  </Button>

                  {/* Bulk Results */}
                  {bulkResults && (
                    <div className="space-y-2">
                      <p className="text-xs font-medium text-white/60">
                        Results: {bulkResults.filter(r => r.success).length} succeeded, {bulkResults.filter(r => !r.success).length} failed
                      </p>
                      <div className="max-h-40 overflow-y-auto space-y-1">
                        {bulkResults.map((r, i) => (
                          <div key={i} className={`text-xs px-3 py-1.5 rounded ${r.success ? 'bg-green-500/10 text-green-400' : 'bg-red-500/10 text-red-400'}`}>
                            <span className="font-mono">{r.accountId}</span>
                            {r.success ? ' - Connected' : ` - ${r.error}`}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}

              {/* CloudWatch Alerts */}
              <CloudWatchAlertToggle />

              <Button onClick={handleComplete} className="w-full bg-white text-black hover:bg-white/90 h-11">
                Back to Connectors
              </Button>
            </CardContent>
          </Card>
        ) : (
          /* Manual Setup Form */
            <Card className="bg-black border-white/10">
              <CardHeader>
              <CardTitle className="text-white">Connect AWS Account</CardTitle>
              <CardDescription className="text-white/50">Create an IAM role and grant Aurora access to your account</CardDescription>
              </CardHeader>
              <CardContent className="space-y-6">

              {/* Role type selector */}
              <div className="space-y-2">
                <p className="text-sm text-white/70 font-medium">Access level</p>
                <RoleTypeToggle value={roleType} onChange={setRoleType} />
              </div>

              {/* Setup method toggle */}
              <div className="space-y-3">
                <p className="text-sm text-white/70 font-medium">1. Create the IAM role</p>
                {methodToggle}
              </div>

              {setupMethod === 'manual' ? (
                /* --- Manual path --- */
                <div className="space-y-3">
                  <p className="text-xs text-white/40">
                    In the AWS IAM Console, create a new role with the trust policy below. Then attach the{' '}
                    <code className="bg-white/5 px-1 py-0.5 rounded text-white/60">
                      {roleType === 'Admin' ? 'AdministratorAccess' : 'ReadOnlyAccess'}
                    </code>{' '}
                    managed policy.
                  </p>

                  <div className="space-y-2">
                    <div className="space-y-1.5">
                      <label htmlFor="aws-onboarding-external-id" className="text-xs text-white/50">External ID</label>
                      <div className="flex gap-2">
                        <Input id="aws-onboarding-external-id" value={onboardingData.externalId} readOnly className="font-mono text-xs bg-white/5 text-white border-white/10 focus-visible:ring-white/20" />
                        <Button variant="outline" size="icon" onClick={() => handleCopy(onboardingData.externalId, 'externalId')} className="border-white/10 hover:bg-white/5 text-white/70 h-8 w-8">
                          {copySuccess['externalId'] ? <CheckCircle className="w-3 h-3" /> : <Copy className="w-3 h-3" />}
                        </Button>
                      </div>
                    </div>

                    <div className="space-y-1.5">
                      <span className="text-xs text-white/50">Trust Policy JSON</span>
                      <div className="relative">
                        <pre className="text-white text-xs whitespace-pre-wrap font-mono bg-black/30 p-3 pr-10 rounded border border-white/10">{trustPolicyJson}</pre>
                        <Button variant="outline" size="icon" onClick={() => handleCopy(trustPolicyJson, 'trustPolicy')} className="absolute top-2 right-2 h-6 w-6 border-white/10 hover:bg-white/5 text-white/70">
                          {copySuccess['trustPolicy'] ? <CheckCircle className="w-3 h-3" /> : <Copy className="w-3 h-3" />}
                        </Button>
                      </div>
                    </div>
                  </div>
                </div>
              ) : (
                /* --- CloudFormation path --- */
                <div className="space-y-3">
                  <p className="text-xs text-white/40">
                    Click below to open the AWS Console with a pre-filled CloudFormation stack.
                    Aurora hosts the template — no setup required on your side.
                  </p>
                  {cfnBaseData ? (
                    <Button onClick={() => { const url = buildQuickCreateUrl(); if (url) window.open(url, '_blank', 'noopener,noreferrer'); }} className="w-full bg-[#FF9900] text-black hover:bg-[#FF9900]/90 h-11 font-medium">
                      <Cloud className="w-4 h-4 mr-2" /> Deploy {roleType === 'Admin' ? 'Admin' : 'Read-Only'} Role in AWS Console
                    </Button>
                  ) : (
                    <div className="bg-white/5 border border-white/10 rounded-lg p-3">
                      <p className="text-xs text-white/40">Loading Quick-Create link...</p>
                    </div>
                  )}
                  <p className="text-xs text-white/30 text-center">
                    Log into the target AWS account, review the stack, check the IAM acknowledgement box, and click Create stack.
                  </p>
                  <Button onClick={handleDownloadCfnTemplate} disabled={isDownloadingCfn} variant="outline" size="sm" className="border-white/10 hover:bg-white/5 text-white/70 text-xs">
                    {isDownloadingCfn ? <Loader2 className="w-3 h-3 animate-spin mr-1.5" /> : <Download className="w-3 h-3 mr-1.5" />}
                    Or download the template YAML
                  </Button>
                </div>
              )}

              {/* Step 2: Paste role ARN */}
              <div className="space-y-3">
                <p className="text-sm text-white/70 font-medium">2. Paste the Role ARN</p>
                <p className="text-xs text-white/40">
                  {setupMethod === 'manual'
                    ? 'After creating the role, copy its ARN from the IAM Console.'
                    : 'After the stack is created, copy the role ARN from the CloudFormation Outputs tab.'}
                </p>
                <Input
                  placeholder="arn:aws:iam::123456789012:role/AuroraReadOnlyRole"
                  value={roleArn}
                  onChange={(e: React.ChangeEvent<HTMLInputElement>) => setRoleArn(e.target.value)}
                  className="bg-white/5 text-white border-white/10 focus-visible:ring-white/20 font-mono text-sm"
                />
              </div>

              {/* Error Display */}
              {error && (
                <div className="space-y-3">
                  <Alert className="bg-red-500/10 border-red-500/20">
                    <AlertCircle className="h-4 w-4 text-red-400" />
                    <AlertDescription className="text-sm text-red-400">
                      {error}
                    </AlertDescription>
                  </Alert>
                  {(error.includes('cannot assume this role') || 
                    error.includes('Access denied') || 
                    error.includes('Role assumption failed')) && (
                    <Alert className="bg-blue-500/10 border-blue-500/20">
                      <Info className="h-4 w-4 text-blue-400" />
                      <AlertDescription className="text-xs text-blue-400">
                        <strong>Propagation Delay:</strong> If you just updated the trust policy, AWS changes can take up to <strong>5 minutes</strong> to propagate. Please wait a few minutes and try again.
                      </AlertDescription>
                    </Alert>
                  )}
                </div>
              )}

              {/* Connect Button */}
              <Button
                onClick={handleSetRole}
                disabled={!roleArn || isSettingRole}
                className="w-full bg-white text-black hover:bg-white/90 h-11"
              >
                {isSettingRole ? (
                  <>
                    <Loader2 className="w-4 h-4 animate-spin mr-2" /> Connecting...
                  </>
                ) : (
                  <>
                    <Cloud className="w-4 h-4 mr-2" /> Connect AWS Account
                  </>
                )}
              </Button>

            </CardContent>
          </Card>
        )}
        </div>

        {/* Disconnect confirmation dialog */}
        <AlertDialog open={disconnectTarget !== null} onOpenChange={(open) => { if (!open) setDisconnectTarget(null); }}>
          <AlertDialogContent className="bg-black border-white/10">
            <AlertDialogHeader>
              <AlertDialogTitle className="text-white">
                {disconnectTarget === 'all' ? 'Disconnect all accounts?' : `Disconnect account ${disconnectTarget}?`}
              </AlertDialogTitle>
              <AlertDialogDescription className="text-white/50">
                This removes Aurora&apos;s connection only. The IAM role still exists in {disconnectTarget === 'all' ? 'your AWS accounts' : 'the AWS account'}.
                To fully revoke access, delete the CloudFormation stack{disconnectTarget === 'all' ? 's (or StackSet)' : ''} in {disconnectTarget === 'all' ? 'those accounts' : 'that account'}.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel className="border-white/10 text-white/70 hover:bg-white/5 hover:text-white">Cancel</AlertDialogCancel>
              <AlertDialogAction
                className="bg-red-600 text-white hover:bg-red-700"
                onClick={() => {
                  if (disconnectTarget === 'all') {
                    handleDisconnect();
                  } else if (disconnectTarget) {
                    handleDeleteAccount(disconnectTarget);
                  }
                  setDisconnectTarget(null);
                }}
              >
                Disconnect
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
    </div>
    </ConnectorAuthGuard>
  );
}
