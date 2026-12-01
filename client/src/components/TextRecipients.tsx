"use client";

import { useCallback, useEffect, useState } from "react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Input } from "@/components/ui/input";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useToast } from "@/hooks/use-toast";
import { useAuth } from "@/hooks/useAuthHooks";
import { canWrite } from "@/lib/roles";
import { Bell, Check, Clock, MessageSquare, Plus, Sparkles, Trash2 } from "lucide-react";
import { NotificationToggle } from "@/components/NotificationToggle";
import {
  addRCAPhone,
  listRCAPhones,
  newRCAPhoneCode,
  removeRCAPhone,
  toggleRCAPhone,
  type ConfirmStep,
  type RCAPhone,
} from "@/lib/services/rcaPhones";

// The three switches. Each is on until someone turns it off: an organization
// opts in by adding a number, not by finding a switch.
const SWITCHES = [
  {
    key: "rca_text_notifications",
    title: "Texts",
    description: "Text the numbers below about incidents",
    icon: <MessageSquare className="h-4 w-4" />,
  },
  {
    key: "rca_text_start_notifications",
    title: "Investigation start",
    description: "Also text when an investigation begins, not only when it ends",
    icon: <Bell className="h-4 w-4" />,
  },
  {
    key: "rca_text_dynamic_alerting",
    title: "Dynamic alerting",
    description: "Text when Aurora decides on its own that something is worth a look",
    icon: <Sparkles className="h-4 w-4" />,
  },
] as const;

type SwitchKey = (typeof SWITCHES)[number]["key"];

/** The Connectors page and the Features tab re-read their state on this event. */
function announceChange() {
  window.dispatchEvent(new Event("providerStateChanged"));
}

/** +14155550123 -> +1 (415) 555-0123; anything else is shown as it is. */
function pretty(phone: string): string {
  const match = /^\+1(\d{3})(\d{3})(\d{4})$/.exec(phone);
  return match ? `+1 (${match[1]}) ${match[2]}-${match[3]}` : phone;
}

export function TextRecipients() {
  const { toast } = useToast();
  const { userId, role } = useAuth();
  const canEdit = canWrite(role);

  const [phones, setPhones] = useState<RCAPhone[]>([]);
  const [configured, setConfigured] = useState(true);
  const [auroraNumber, setAuroraNumber] = useState("");
  const [isLoading, setIsLoading] = useState(true);

  const [switches, setSwitches] = useState<Record<SwitchKey, boolean>>({
    rca_text_notifications: true,
    rca_text_start_notifications: true,
    rca_text_dynamic_alerting: true,
  });
  const [switchesLoading, setSwitchesLoading] = useState(true);
  const [saving, setSaving] = useState<Partial<Record<SwitchKey, boolean>>>({});

  const [isAddOpen, setIsAddOpen] = useState(false);
  const [newPhone, setNewPhone] = useState("");
  const [consent, setConsent] = useState(false);
  const [isAdding, setIsAdding] = useState(false);
  // The number waiting for its code, and the step that confirms it.
  const [confirming, setConfirming] = useState<{ phone: string; step: ConfirmStep } | null>(null);

  const fail = useCallback((error: unknown, fallback: string) => {
    toast({
      title: "Error",
      description: error instanceof Error ? error.message : fallback,
      variant: "destructive",
    });
  }, [toast]);

  const load = useCallback(async () => {
    if (!userId) return;
    try {
      const data = await listRCAPhones();
      setPhones(data.phones);
      setConfigured(data.configured);
      setAuroraNumber(data.aurora_number);
    } catch (error) {
      fail(error, "Failed to load phone numbers");
    } finally {
      setIsLoading(false);
    }
  }, [userId, fail]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!userId) return;
    let cancelled = false;
    void (async () => {
      const loaded: Partial<Record<SwitchKey, boolean>> = {};
      await Promise.all(SWITCHES.map(async ({ key }) => {
        try {
          const response = await fetch(`/api/proxy/user-preferences?key=${key}`);
          if (!response.ok) return;
          const data = await response.json();
          if (data.value !== null && data.value !== undefined) {
            loaded[key] = data.value === true || data.value === "true";
          }
        } catch {
          // Keeps the default (on), which is also what the server assumes.
        }
      }));
      if (!cancelled) {
        setSwitches(prev => ({ ...prev, ...loaded }));
        setSwitchesLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [userId]);

  // While a number waits for its code, look for the confirmation every few seconds.
  useEffect(() => {
    if (!confirming) return;
    const timer = setInterval(async () => {
      try {
        const data = await listRCAPhones();
        setPhones(data.phones);
        if (data.phones.some(p => p.phone === confirming.phone && p.is_verified)) {
          setConfirming(null);
          announceChange();
          toast({ title: "Number confirmed", description: `${pretty(confirming.phone)} will now get incident texts` });
        }
      } catch {
        // The next tick tries again.
      }
    }, 4000);
    return () => clearInterval(timer);
  }, [confirming, toast]);

  const saveSwitch = async (key: SwitchKey, value: boolean) => {
    setSwitches(prev => ({ ...prev, [key]: value }));
    setSaving(prev => ({ ...prev, [key]: true }));
    try {
      const response = await fetch(`/api/proxy/user-preferences`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, value }),
      });
      if (!response.ok) throw new Error("Failed to save");
    } catch (error) {
      setSwitches(prev => ({ ...prev, [key]: !value }));
      fail(error, "Failed to save");
    } finally {
      setSaving(prev => ({ ...prev, [key]: false }));
    }
  };

  const add = async () => {
    if (!newPhone.trim()) {
      toast({ title: "Error", description: "Enter a phone number", variant: "destructive" });
      return;
    }
    try {
      setIsAdding(true);
      const step = await addRCAPhone(newPhone.trim(), consent);
      setIsAddOpen(false);
      setNewPhone("");
      setConsent(false);
      await load();
      setConfirming({ phone: step.phone, step });
    } catch (error) {
      fail(error, "Failed to add phone number");
    } finally {
      setIsAdding(false);
    }
  };

  const showCode = async (phone: RCAPhone) => {
    try {
      const step = await newRCAPhoneCode(phone.id);
      setConfirming({ phone: step.phone, step });
    } catch (error) {
      fail(error, "Failed to make a new code");
    }
  };

  const toggle = async (phone: RCAPhone) => {
    try {
      await toggleRCAPhone(phone.id, !phone.is_enabled);
      await load();
    } catch (error) {
      fail(error, "Failed to update phone number");
    }
  };

  const remove = async (phone: RCAPhone) => {
    if (!confirm(`Remove ${pretty(phone.phone)}?`)) return;
    try {
      await removeRCAPhone(phone.id);
      await load();
      announceChange();
    } catch (error) {
      fail(error, "Failed to remove phone number");
    }
  };

  const textsOn = switches.rca_text_notifications;

  return (
    <>
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <MessageSquare className="h-5 w-5" />
            Text Messages
          </CardTitle>
          <CardDescription>
            Aurora texts these numbers about incidents, and answers questions they text back. Read-only: a text can ask, never change anything.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {!configured && (
            <div className="text-sm text-muted-foreground p-4 border border-dashed rounded-lg">
              Text messaging is not set up on this Aurora install.
            </div>
          )}

          <div className="flex items-center justify-between">
            <p className="text-xs text-muted-foreground">
              {auroraNumber ? `Aurora's number is ${pretty(auroraNumber)}. ` : ""}
              Aurora never texts a number until its owner has texted Aurora first.
            </p>
            <Button
              variant="outline"
              size="sm"
              onClick={() => setIsAddOpen(true)}
              className="flex items-center gap-2 shrink-0"
              disabled={!canEdit || !configured}
            >
              <Plus className="h-4 w-4" />
              Add Number
            </Button>
          </div>

          {isLoading ? (
            <div className="flex items-center justify-center p-6">
              <div className="h-5 w-5 animate-spin rounded-full border-2 border-muted-foreground border-t-transparent" />
            </div>
          ) : phones.length === 0 ? (
            <div className="text-sm text-muted-foreground p-4 border border-dashed rounded-lg text-center">
              No phone numbers added
            </div>
          ) : (
            <div className="space-y-2">
              {phones.map(phone => (
                <div
                  key={phone.id}
                  className="flex items-center justify-between p-3 border rounded-lg transition-colors hover:bg-muted/50"
                >
                  <div className="flex items-center gap-3 flex-1 min-w-0">
                    <span className="text-sm truncate font-mono">{pretty(phone.phone)}</span>
                    {phone.is_verified ? (
                      <Badge variant="default" className="bg-green-600 shrink-0 flex items-center gap-1">
                        <Check className="h-3 w-3" />
                        Confirmed
                      </Badge>
                    ) : (
                      <Badge variant="secondary" className="shrink-0 flex items-center gap-1">
                        <Clock className="h-3 w-3" />
                        Waiting for its code
                      </Badge>
                    )}
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    {phone.is_verified && (
                      <Switch checked={phone.is_enabled} onCheckedChange={() => toggle(phone)} disabled={!canEdit} />
                    )}
                    {!phone.is_verified && canEdit && (
                      <Button variant="ghost" size="sm" onClick={() => showCode(phone)}>
                        Show code
                      </Button>
                    )}
                    {canEdit && (
                      <Button variant="ghost" size="sm" onClick={() => remove(phone)} aria-label={`Remove ${pretty(phone.phone)}`}>
                        <Trash2 className="h-4 w-4 text-destructive" />
                      </Button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}

          <div className="space-y-3 pt-2">
            {SWITCHES.map(({ key, title, description, icon }) => (
              <NotificationToggle
                key={key}
                title={title}
                description={description}
                icon={icon}
                checked={switches[key]}
                onChange={checked => saveSwitch(key, checked)}
                isLoading={switchesLoading || !!saving[key]}
                disabled={!canEdit || (key !== "rca_text_notifications" && !textsOn)}
              />
            ))}
          </div>
        </CardContent>
      </Card>

      {/* Add a number */}
      <Dialog open={isAddOpen} onOpenChange={setIsAddOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Add Your Phone Number</DialogTitle>
            <DialogDescription>
              Aurora shows you a code. You text that code to Aurora from this phone, and that confirms the number is yours.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <Label htmlFor="new-phone">Phone Number</Label>
              <Input
                id="new-phone"
                type="tel"
                placeholder="+1 415 555 0123"
                value={newPhone}
                onChange={e => setNewPhone(e.target.value)}
                onKeyDown={e => e.key === "Enter" && consent && add()}
              />
            </div>
            <div className="flex items-start gap-3">
              <Checkbox
                id="text-consent"
                checked={consent}
                onCheckedChange={value => setConsent(value === true)}
                className="mt-0.5"
              />
              <Label htmlFor="text-consent" className="text-sm font-normal leading-snug text-muted-foreground">
                I agree to get text messages from Aurora at this number about incidents in my organization. Message and data rates may apply. I can remove the number here at any time.
              </Label>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setIsAddOpen(false)}>
              Cancel
            </Button>
            <Button onClick={add} disabled={isAdding || !consent}>
              {isAdding ? "Adding..." : "Get My Code"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Confirm it by texting the code */}
      <Dialog open={!!confirming} onOpenChange={open => !open && setConfirming(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Text This Code to Aurora</DialogTitle>
            <DialogDescription>
              From {confirming ? pretty(confirming.phone) : "your phone"}, text the code below to{" "}
              {confirming?.step.aurora_number ? pretty(confirming.step.aurora_number) : "Aurora's number"}.
            </DialogDescription>
          </DialogHeader>
          <div className="py-4 space-y-3 text-center">
            <div className="text-4xl font-mono tracking-widest">{confirming?.step.code}</div>
            <p className="text-sm text-muted-foreground">
              The code is good for {confirming?.step.expires_in_minutes ?? 15} minutes. This window closes by itself once Aurora gets your text.
            </p>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirming(null)}>
              Close
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
