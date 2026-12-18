"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { AlertCircle, CheckCircle2, Loader2, LogOut, ShieldCheck, Upload, Wand2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { DisconnectConfirmDialog } from "@/components/ui/disconnect-confirm-dialog";
import { useToast } from "@/hooks/use-toast";
import { jsonFetcher, useQuery } from "@/lib/query";
import { providerPreferencesService } from "@/lib/services/providerPreferences";
import { fetchConnectedAccounts } from "@/lib/connected-accounts-cache";
import ConnectorAuthGuard from "@/components/connectors/ConnectorAuthGuard";
import {
  EMPTY_OCI_FORM,
  OCI_MAX_KEY_BYTES,
  buildConnectPayload,
  parseOciConfigSnippet,
  type OciFormValues,
} from "@/lib/oci-config";

const STATUS_KEY = "/api/proxy/oci/status";
const STATE_EVENTS = ["ociStateChanged", "providerStateChanged"];
const SETUP_GUIDE = "https://arvo-ai.github.io/aurora/docs/integrations/oracle-cloud#set-up-in-the-oracle-console";
const ORACLE_KEY_GUIDE = "https://docs.oracle.com/en-us/iaas/Content/API/Concepts/apisigningkey.htm";
const LINK = "text-blue-600 dark:text-blue-400 hover:underline";

interface OciStatus {
  connected: boolean;
  tenancyOcid?: string;
  region?: string;
  fingerprint?: string;
  userOcid?: string;
  defaultCompartmentOcid?: string;
  subscribedRegions?: string[];
}

/** The server's message for a failed request, or `fallback` when there is none (or no response at all). */
async function errorText(response: Response | null, fallback: string): Promise<string> {
  const body = await response?.json().catch(() => null);
  return typeof body?.error === "string" ? body.error : fallback;
}

/** Tell the rest of the app that the connection changed. The status query on this page listens too. */
function announce(connected: boolean) {
  if (connected) localStorage.setItem("isOCIConnected", "true");
  else localStorage.removeItem("isOCIConnected");
  void fetchConnectedAccounts(true).catch(() => {});
  STATE_EVENTS.forEach((name) => window.dispatchEvent(new CustomEvent(name)));
}

function Connection({ status }: Readonly<{ status: OciStatus }>) {
  const { toast } = useToast();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [disconnecting, setDisconnecting] = useState(false);

  const handleDisconnect = async () => {
    setDisconnecting(true);
    const request = fetch("/api/connected-accounts/oci", { method: "DELETE", credentials: "include" });
    const response = await request.catch(() => null);
    setDisconnecting(false);
    if (!response?.ok) {
      const description = await errorText(response, "Failed to disconnect Oracle Cloud.");
      toast({ title: "Error", description, variant: "destructive" });
      // The connection can be gone all the same: its record is deleted before its key.
      const now = await fetch(STATUS_KEY, { credentials: "include" }).then((r) => r.json()).catch(() => null);
      if (now?.connected === false) announce(false);
      return;
    }
    announce(false);
    toast({ title: "Disconnected", description: "Oracle Cloud disconnected." });
  };

  const root = status.defaultCompartmentOcid === status.tenancyOcid;
  const rows = [
    ["Tenancy OCID", status.tenancyOcid],
    ["User OCID", status.userOcid],
    ["Region", status.region],
    ["Subscribed regions", status.subscribedRegions?.join(", ")],
    ["Key fingerprint", status.fingerprint],
    ["Default compartment", root ? "Root compartment (the tenancy)" : status.defaultCompartmentOcid],
  ];
  return (
    <Card className="mb-6">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          Connected tenancy <Badge variant="secondary">Read-only</Badge>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        {rows.map(([label, value]) => (
          <div key={label} className="grid gap-0.5 text-sm sm:grid-cols-[10rem_1fr] sm:gap-2">
            <span className="text-muted-foreground">{label}</span>
            <span className="break-all font-mono text-xs">{value}</span>
          </div>
        ))}
        <div className="flex justify-end pt-2">
          <Button variant="destructive" size="sm" onClick={() => setConfirmOpen(true)} disabled={disconnecting}>
            {disconnecting ? <Loader2 className="h-4 w-4 mr-2 animate-spin" /> : <LogOut className="h-4 w-4 mr-2" />}
            Disconnect
          </Button>
        </div>
        <DisconnectConfirmDialog
          open={confirmOpen}
          onOpenChange={setConfirmOpen}
          connectorName="Oracle Cloud"
          onConfirm={handleDisconnect}
          description="This removes the Oracle Cloud API key from Aurora. Aurora will no longer be able to inspect this tenancy. It does not revoke the key at Oracle: delete it there too. You can reconnect at any time."
        />
      </CardContent>
    </Card>
  );
}

export default function OciOnboardingPage() {
  const router = useRouter();
  const { toast } = useToast();
  const status = useQuery<OciStatus>(STATUS_KEY, jsonFetcher, { revalidateOnEvents: STATE_EVENTS });
  const connected = status.data?.connected === true;

  const [values, setValues] = useState(EMPTY_OCI_FORM);
  const [snippet, setSnippet] = useState("");
  const [snippetNote, setSnippetNote] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notes, setNotes] = useState<string[]>([]);

  const setField = (field: keyof OciFormValues, value: string) => setValues((prev) => ({ ...prev, [field]: value }));

  const handleAutofill = () => {
    const { user, fingerprint, tenancy, region } = parseOciConfigSnippet(snippet);
    const found = Boolean(user || fingerprint || tenancy || region);
    setValues((prev) => ({
      ...prev,
      userOcid: user ?? prev.userOcid,
      fingerprint: fingerprint ?? prev.fingerprint,
      tenancyOcid: tenancy ?? prev.tenancyOcid,
      region: region ?? prev.region,
    }));
    setSnippetNote(found
      ? "Fields filled, and the box cleared. Now add the private key."
      : "No user, fingerprint, tenancy or region lines were found in the snippet.");
    // The snippet may hold a pass_phrase line; don't keep it around.
    setSnippet("");
  };

  const handleFileChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    // Clear the input so selecting the same file twice still fires change.
    event.target.value = "";
    if (!file) return;
    if (file.size > OCI_MAX_KEY_BYTES) {
      setError("That file is too large to be an OCI API private key. Choose the private key .pem file.");
      return;
    }
    setError(null);
    setField("privateKey", await file.text().catch(() => ""));
  };

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setIsSubmitting(true);
    setError(null);
    setNotes([]);
    try {
      const response = await fetch("/api/proxy/oci/connect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify(buildConnectPayload(values)),
      });
      if (!response.ok) {
        setError(await errorText(response, "Failed to connect Oracle Cloud."));
        return;
      }
      const body = await response.json().catch(() => null);
      const serverNotes: string[] = Array.isArray(body?.notes) ? body.notes : [];
      // Don't keep the private key in the page once the server has it.
      setValues(EMPTY_OCI_FORM);
      announce(true);
      // The connected card appears at the top; the form the user just sent is further down.
      window.scrollTo({ top: 0, behavior: "smooth" });
      await providerPreferencesService.smartAutoSelect("oci", true).catch(() => {});
      toast({
        title: "Oracle Cloud connected",
        description: body?.fingerprint ? `Key fingerprint ${body.fingerprint}.` : undefined,
      });
      if (serverNotes.length === 0) router.push("/chat");
      else setNotes(serverNotes);
    } catch {
      setError("Could not reach Aurora. Check your connection and try again.");
    } finally {
      setIsSubmitting(false);
    }
  };

  const textField = (field: keyof OciFormValues, label: string, placeholder: string, optionalHelp?: string) => (
    <div className="grid gap-1.5">
      <Label htmlFor={field}>{label}</Label>
      <Input
        id={field}
        type={field === "passphrase" ? "password" : "text"}
        value={values[field]}
        placeholder={placeholder}
        onChange={(e) => setField(field, e.target.value)}
        disabled={isSubmitting}
        required={!optionalHelp}
        spellCheck={false}
        autoComplete="off"
        className="font-mono text-xs"
      />
      {optionalHelp && <p className="text-xs text-muted-foreground">{optionalHelp}</p>}
    </div>
  );

  return (
    <ConnectorAuthGuard connectorName="Oracle Cloud">
      <div className="container mx-auto py-8 px-4 max-w-3xl">
        <div className="mb-6">
          <h1 className="text-3xl font-bold">Oracle Cloud Integration</h1>
          <p className="text-muted-foreground mt-1">
            Connect an Oracle Cloud Infrastructure tenancy with an API signing key.
          </p>
        </div>

        {connected && notes.length > 0 && (
          <Alert className="mb-6">
            <CheckCircle2 className="h-4 w-4" />
            <AlertTitle>Oracle Cloud connected</AlertTitle>
            <AlertDescription>
              <ul className="list-disc pl-4 space-y-1">
                {notes.map((note) => (
                  <li key={note}>{note}</li>
                ))}
              </ul>
            </AlertDescription>
          </Alert>
        )}
        {connected && status.data && <Connection status={status.data} />}

        <Card>
          <CardHeader>
            <CardTitle>{connected ? "Replace the key" : "Connect your tenancy"}</CardTitle>
            <CardDescription>
              Add an API key to an OCI user, then paste its details below.
              {connected && " Connecting again replaces the stored key."}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-6">
            <p className="flex items-start gap-2.5 p-3 rounded-lg bg-muted/50 text-xs">
              <ShieldCheck className="h-4 w-4 text-green-600 dark:text-green-500 shrink-0 mt-0.5" />
              <span>
                <strong>Read-only:</strong> Aurora can inspect your Oracle Cloud resources but cannot change them. Your
                private key is sent once over an encrypted connection and kept in Aurora&apos;s secrets store; it is never shown again.
              </span>
            </p>

            <ol className="list-decimal pl-5 space-y-1 text-sm">
              <li>
                In the OCI Console, open{" "}
                <strong>Identity &amp; Security → Domains → (your domain) → Users → (the Aurora user) → API keys</strong>.
                Use a dedicated user whose group has only <code className="font-mono text-xs">read</code> or{" "}
                <code className="font-mono text-xs">inspect</code> policies, not your own profile. See{" "}
                <a href={SETUP_GUIDE} target="_blank" rel="noopener noreferrer" className={LINK}>
                  Aurora&apos;s setup guide
                </a>
                .
              </li>
              <li>
                Click <strong>Add API key</strong>, choose <strong>Generate API key pair</strong> and click{" "}
                <strong>Download private key</strong>. This is a <code className="font-mono text-xs">.pem</code> file;
                don&apos;t use the public key. See{" "}
                <a href={ORACLE_KEY_GUIDE} target="_blank" rel="noopener noreferrer" className={LINK}>
                  Oracle&apos;s guide to API signing keys
                </a>
                .
              </li>
              <li>
                Click <strong>Add</strong>, then copy the configuration file preview and paste it into{" "}
                <strong>Autofill</strong> below. It fills the tenancy, user, region and fingerprint fields.
              </li>
            </ol>

            <div className="grid gap-1.5 rounded-lg border p-3">
              <Label htmlFor="oci-snippet">Autofill from OCI config</Label>
              <Textarea
                id="oci-snippet"
                value={snippet}
                onChange={(e) => setSnippet(e.target.value)}
                placeholder={"[DEFAULT]\nuser=ocid1.user.oc1..…\nfingerprint=aa:bb:…\ntenancy=ocid1.tenancy.oc1..…\nregion=us-ashburn-1\nkey_file=<path to your private keyfile>"}
                className="min-h-[110px] font-mono text-xs"
                spellCheck={false}
                autoComplete="off"
                disabled={isSubmitting}
              />
              <div className="flex items-center justify-between gap-2">
                <p className="text-xs text-muted-foreground">
                  {snippetNote || "Fills the user, fingerprint, tenancy and region fields."}
                </p>
                <Button type="button" variant="outline" size="sm" onClick={handleAutofill} disabled={!snippet.trim()}>
                  <Wand2 className="h-4 w-4 mr-2" />
                  Autofill
                </Button>
              </div>
            </div>

            <form onSubmit={handleSubmit} className="space-y-4">
              {textField("tenancyOcid", "Tenancy OCID *", "ocid1.tenancy.oc1..aaaa…")}
              {textField("userOcid", "User OCID *", "ocid1.user.oc1..aaaa…")}
              {textField("region", "Region *", "us-ashburn-1")}

              <div className="grid gap-1.5">
                <Label htmlFor="privateKey">Private key * (the .pem file from step 2)</Label>
                <div className="flex items-center gap-3">
                  {/* Visually hidden but focusable, so a keyboard reaches it; the label shows its focus. */}
                  <input
                    id="oci-key-upload"
                    type="file"
                    accept=".pem,.key,.txt"
                    className="peer sr-only"
                    onChange={handleFileChange}
                    disabled={isSubmitting}
                  />
                  <Label
                    htmlFor="oci-key-upload"
                    className="flex items-center gap-2 px-4 py-2 rounded-md border cursor-pointer hover:bg-muted/50 transition-colors text-sm peer-focus-visible:ring-2 peer-focus-visible:ring-ring peer-focus-visible:ring-offset-2"
                  >
                    <Upload className="h-4 w-4" />
                    Choose .pem file
                  </Label>
                  <span className="text-xs text-muted-foreground">or paste it below. The file is read in your browser.</span>
                </div>
                <Textarea
                  id="privateKey"
                  value={values.privateKey}
                  onChange={(e) => setField("privateKey", e.target.value)}
                  placeholder={"-----BEGIN PRIVATE KEY-----\n…"}
                  className="min-h-[140px] font-mono text-xs"
                  required
                  spellCheck={false}
                  autoComplete="off"
                  disabled={isSubmitting}
                />
              </div>

              {textField("passphrase", "Passphrase (optional)", "", "Only if your key is encrypted.")}
              {textField(
                "fingerprint",
                "Fingerprint (optional)",
                "aa:bb:cc:…",
                "We compute it from the key and check it against this if you fill it in.",
              )}
              {textField(
                "defaultCompartmentOcid",
                "Default compartment OCID (optional)",
                "ocid1.compartment.oc1..aaaa…",
                "Defaults to the tenancy's root compartment. Connect again to change it.",
              )}

              {error && (
                <Alert variant="destructive">
                  <AlertCircle className="h-4 w-4" />
                  <AlertDescription className="whitespace-pre-line">{error}</AlertDescription>
                </Alert>
              )}

              <div className="flex items-center justify-end pt-2">
                <Button type="submit" disabled={isSubmitting}>
                  {isSubmitting && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                  {isSubmitting ? "Connecting..." : "Connect Oracle Cloud"}
                </Button>
              </div>
            </form>
          </CardContent>
        </Card>

        <div className="mt-6 text-center">
          <Button variant="ghost" onClick={() => router.push("/chat")}>
            ← Back to Chat
          </Button>
        </div>
      </div>
    </ConnectorAuthGuard>
  );
}
