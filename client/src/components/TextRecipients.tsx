"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Switch } from "@/components/ui/switch";
import { Input } from "@/components/ui/input";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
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
import { canWrite, isAdmin } from "@/lib/roles";
import { Check, Clock, MessageSquare, Plus, Sparkles, Trash2, Zap } from "lucide-react";
import { NotificationToggle } from "@/components/NotificationToggle";
import {
  addRCAPhone,
  browserTimezone,
  listRCAPhones,
  newRCAPhoneCode,
  removeRCAPhone,
  setMyTimezone,
  toggleRCAPhone,
  type ConfirmStep,
  type RCAPhone,
  type RCAPhoneMember,
} from "@/lib/services/rcaPhones";

// The organization's two switches. Each is on until someone turns it off: an
// organization opts in by adding a number, not by finding a switch.
const SWITCHES = [
  {
    key: "rca_text_notifications",
    title: "Texts",
    description: "Text the people an investigation concerns when it finishes, with the cause it found",
    icon: <MessageSquare className="h-4 w-4" />,
  },
  {
    key: "rca_text_dynamic_alerting",
    title: "Dynamic alerting",
    description: "Text when Aurora decides on its own that something is worth a look",
    icon: <Sparkles className="h-4 w-4" />,
  },
  {
    key: "alert_most_likely_person",
    title: "Tell someone right away",
    description: "When something serious breaks, tell the most likely person at once, by text or by Slack message without a number, instead of texting when the investigation finishes. Only an admin can change this",
    icon: <Zap className="h-4 w-4" />,
  },
] as const;

type SwitchKey = (typeof SWITCHES)[number]["key"];

const DOCS_URL = "https://arvo-ai.github.io/aurora/docs/integrations/connectors#text-messages";
/** The drop-down's value for "my own account". */
const ME = "me";

/** The Connectors page and the Features tab re-read their state on this event. */
function announceChange() {
  window.dispatchEvent(new Event("providerStateChanged"));
}

/** +14155550123 -> +1 (415) 555-0123; anything else is shown as it is. */
function pretty(phone: string): string {
  const match = /^\+1(\d{3})(\d{3})(\d{4})$/.exec(phone);
  return match ? `+1 (${match[1]}) ${match[2]}-${match[3]}` : phone;
}

/** The numbers, and everything a person can do to one. Shared by both places they show. */
function useTextNumbers() {
  const { toast } = useToast();
  const { userId } = useAuth();

  const [phones, setPhones] = useState<RCAPhone[]>([]);
  const [configured, setConfigured] = useState(true);
  const [auroraNumber, setAuroraNumber] = useState("");
  const [canManage, setCanManage] = useState(false);
  const [members, setMembers] = useState<RCAPhoneMember[]>([]);
  // The signed-in person's own timezone. Null until one is saved.
  const [timezone, setTimezone] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  // Your own number waiting for its code, and the step that confirms it.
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
      setCanManage(data.can_manage);
      setMembers(data.members);
      setTimezone(data.timezone ?? null);
    } catch (error) {
      fail(error, "Failed to load phone numbers");
    } finally {
      setIsLoading(false);
    }
  }, [userId, fail]);

  useEffect(() => {
    void load();
  }, [load]);

  // While one of your numbers waits with a live code, look for the confirmation
  // every few seconds, whether or not the code's window is still open. It ends by
  // itself: a confirmed number, or a code that has expired, is no longer waiting.
  const waiting = phones
    .filter(p => p.is_mine && !p.is_verified && p.confirm_code)
    .map(p => p.phone)
    .sort()
    .join(",");

  useEffect(() => {
    if (!waiting) return;
    const wanted = new Set(waiting.split(","));
    // An answer that arrives after this effect was cleaned up is dropped: the
    // list may have changed since (a number removed), and it must not be put back.
    let cancelled = false;
    const timer = setInterval(async () => {
      try {
        const data = await listRCAPhones();
        if (cancelled) return;
        setPhones(data.phones);
        const confirmed = data.phones.filter(p => p.is_mine && p.is_verified && wanted.has(p.phone));
        if (confirmed.length === 0) return;
        setConfirming(current => (current && confirmed.some(p => p.phone === current.phone) ? null : current));
        announceChange();
        for (const phone of confirmed) {
          toast({ title: "Number confirmed", description: `${pretty(phone.phone)} will now get incident texts` });
        }
      } catch {
        // The next tick tries again.
      }
    }, 4000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [waiting, toast]);

  /** Returns whether the number was added. */
  const add = async (phone: string, consent: boolean, ownerId?: string): Promise<boolean> => {
    try {
      const step = await addRCAPhone(phone, consent, ownerId);
      await load();
      if (step.code) {
        setConfirming({ phone: step.phone, step });
      } else {
        // Someone else's number: its code is theirs to see, not the admin's.
        toast({ title: "Number added", description: `${pretty(step.phone)}: ${step.instruction}` });
      }
      return true;
    } catch (error) {
      fail(error, "Failed to add phone number");
      return false;
    }
  };

  const showCode = async (phone: RCAPhone) => {
    try {
      const step = await newRCAPhoneCode(phone.id);
      // Reloaded so the number counts as waiting again and its confirmation is looked for.
      await load();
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

  /** *quiet* is for the first save of the browser's own timezone: nobody chose anything, so nothing is said. */
  const saveTimezone = async (name: string, quiet = false) => {
    const before = timezone;
    setTimezone(name);
    try {
      await setMyTimezone(name);
    } catch (error) {
      setTimezone(before);
      if (!quiet) fail(error, "Failed to save the timezone");
    }
  };

  return {
    userId, phones, configured, auroraNumber, canManage, members, isLoading,
    confirming, setConfirming, add, showCode, toggle, remove, timezone, saveTimezone,
  };
}

type TextNumbers = ReturnType<typeof useTextNumbers>;

/** What an install has to do once before anyone can add a number. */
function SetupSteps() {
  return (
    <div className="text-sm text-muted-foreground p-4 border border-dashed rounded-lg space-y-2">
      <p className="font-medium text-foreground">Text messaging is not set up on this Aurora install.</p>
      <p>Whoever runs this install sets it up once:</p>
      <ol className="list-decimal pl-5 space-y-1">
        <li>Create a line and an API token at Linq (linqapp.com).</li>
        <li>
          Set <code className="font-mono text-xs">LINQ_API_TOKEN</code> and{" "}
          <code className="font-mono text-xs">LINQ_PHONE_NUMBER</code> in Aurora&apos;s environment.
        </li>
        <li>
          Create a Linq webhook subscription for <code className="font-mono text-xs">message.received</code> that
          points at <code className="font-mono text-xs">/text/inbound</code> on Aurora&apos;s API, and set{" "}
          <code className="font-mono text-xs">LINQ_WEBHOOK_SECRET</code> to the signing secret it returns. It is shown once.
        </li>
        <li>Restart Aurora.</li>
      </ol>
      <p>
        <a href={DOCS_URL} target="_blank" rel="noopener noreferrer" className="underline">
          Setup guide
        </a>
      </p>
    </div>
  );
}

function NumberRow({ phone, numbers, showOwner }: {
  readonly phone: RCAPhone;
  readonly numbers: TextNumbers;
  /** In the organization's list, say whose number it is. */
  readonly showOwner: boolean;
}) {
  const owner = phone.is_mine ? "You" : phone.owner_name;
  return (
    <div className="flex items-center justify-between p-3 border rounded-lg transition-colors hover:bg-muted/50">
      <div className="flex items-center gap-3 flex-1 min-w-0">
        <span className="text-sm truncate font-mono">{pretty(phone.phone)}</span>
        {showOwner && <span className="text-sm text-muted-foreground truncate">{owner}</span>}
        {phone.is_verified ? (
          <Badge variant="default" className="bg-green-600 shrink-0 flex items-center gap-1">
            <Check className="h-3 w-3" />
            Confirmed
          </Badge>
        ) : (
          <Badge variant="secondary" className="shrink-0 flex items-center gap-1">
            <Clock className="h-3 w-3" />
            {phone.is_mine ? "Waiting for its code" : `Waiting for ${phone.owner_name} to confirm`}
          </Badge>
        )}
      </div>
      <div className="flex items-center gap-2 shrink-0">
        {phone.is_verified && (
          <Switch
            checked={phone.is_enabled}
            onCheckedChange={() => numbers.toggle(phone)}
            aria-label={`Texts to ${pretty(phone.phone)}`}
          />
        )}
        {!phone.is_verified && phone.is_mine && (
          <Button variant="ghost" size="sm" onClick={() => numbers.showCode(phone)}>
            Show code
          </Button>
        )}
        <Button variant="ghost" size="sm" onClick={() => numbers.remove(phone)} aria-label={`Remove ${pretty(phone.phone)}`}>
          <Trash2 className="h-4 w-4 text-destructive" />
        </Button>
      </div>
    </div>
  );
}

function NumberList({ phones, numbers, showOwner, empty }: {
  readonly phones: RCAPhone[];
  readonly numbers: TextNumbers;
  readonly showOwner: boolean;
  readonly empty: string;
}) {
  if (numbers.isLoading) {
    return (
      <div className="flex items-center justify-center p-6">
        <div className="h-5 w-5 animate-spin rounded-full border-2 border-muted-foreground border-t-transparent" />
      </div>
    );
  }
  if (phones.length === 0) {
    return (
      <div className="text-sm text-muted-foreground p-4 border border-dashed rounded-lg text-center">{empty}</div>
    );
  }
  return (
    <div className="space-y-2">
      {phones.map(phone => (
        <NumberRow key={phone.id} phone={phone} numbers={numbers} showOwner={showOwner} />
      ))}
    </div>
  );
}

/** The two windows: type a number in, then text its code to Aurora. */
function NumberDialogs({ numbers, isAddOpen, setIsAddOpen, assignable }: {
  readonly numbers: TextNumbers;
  readonly isAddOpen: boolean;
  readonly setIsAddOpen: (open: boolean) => void;
  /** An admin may put the number on a member's account instead of their own. */
  readonly assignable: boolean;
}) {
  const { toast } = useToast();
  const [newPhone, setNewPhone] = useState("");
  const [owner, setOwner] = useState(ME);
  const [consent, setConsent] = useState(false);
  const [isAdding, setIsAdding] = useState(false);
  const { confirming, setConfirming } = numbers;
  const forMe = owner === ME;
  const others = numbers.members.filter(member => member.id !== numbers.userId);
  const ready = forMe ? consent : true;

  const add = async () => {
    if (!newPhone.trim()) {
      toast({ title: "Error", description: "Enter a phone number", variant: "destructive" });
      return;
    }
    setIsAdding(true);
    const added = await numbers.add(newPhone.trim(), consent, forMe ? undefined : owner);
    setIsAdding(false);
    if (added) {
      setIsAddOpen(false);
      setNewPhone("");
      setOwner(ME);
      setConsent(false);
    }
  };

  return (
    <>
      <Dialog open={isAddOpen} onOpenChange={setIsAddOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Add a Phone Number</DialogTitle>
            <DialogDescription>
              {forMe
                ? "Aurora shows you a code. You text that code to Aurora from this phone, and that confirms the number is yours."
                : "The number goes on that person's account. They see a code under Settings, Account, and text it to Aurora from the phone to confirm it."}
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
                onKeyDown={e => e.key === "Enter" && ready && add()}
              />
            </div>
            {assignable && others.length > 0 && (
              <div className="space-y-2">
                <Label htmlFor="phone-owner">Belongs to</Label>
                <Select value={owner} onValueChange={setOwner}>
                  <SelectTrigger id="phone-owner">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={ME}>Me</SelectItem>
                    {others.map(member => (
                      <SelectItem key={member.id} value={member.id}>{member.name}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <p className="text-xs text-muted-foreground">
                  Questions texted from a number are answered with its owner&apos;s access.
                </p>
              </div>
            )}
            {forMe && (
              <div className="flex items-start gap-3">
                <Checkbox
                  id="text-consent"
                  checked={consent}
                  onCheckedChange={value => setConsent(value === true)}
                  className="mt-0.5"
                />
                <Label htmlFor="text-consent" className="text-sm font-normal leading-snug text-muted-foreground">
                  I agree to get text messages from Aurora at this number about incidents in my organization. Message and data rates may apply. I can remove the number here at any time, or text STOP (and START to get texts again).
                </Label>
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setIsAddOpen(false)}>
              Cancel
            </Button>
            <Button onClick={add} disabled={isAdding || !ready}>
              {isAdding ? "Adding..." : forMe ? "Get My Code" : "Add Number"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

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

function AddButton({ numbers, onClick }: { readonly numbers: TextNumbers; readonly onClick: () => void }) {
  return (
    <Button
      variant="outline"
      size="sm"
      onClick={onClick}
      className="flex items-center gap-2 shrink-0"
      disabled={!numbers.configured}
    >
      <Plus className="h-4 w-4" />
      Add Number
    </Button>
  );
}

function AuroraNumberLine({ numbers }: { readonly numbers: TextNumbers }) {
  return (
    <p className="text-xs text-muted-foreground">
      {numbers.auroraNumber ? `Aurora's number is ${pretty(numbers.auroraNumber)}. ` : ""}
      Aurora never texts a number until its owner has texted Aurora first.
    </p>
  );
}

/** Every timezone this browser knows, with UTC and the current choice always among them. */
function timezoneChoices(current: string): string[] {
  const supported = (Intl as unknown as { supportedValuesOf?: (key: string) => string[] }).supportedValuesOf;
  let known: string[] = [];
  try {
    known = supported ? supported("timeZone") : [];
  } catch {
    known = [];
  }
  return [...new Set(["UTC", ...known, current])].sort((a, b) => a.localeCompare(b));
}

/**
 * The clock your Dynamic alerting texts keep to. It starts as the timezone of
 * the browser the number was added from, and is yours to change.
 */
function TimezoneRow({ numbers }: { readonly numbers: TextNumbers }) {
  const { isLoading, timezone, saveTimezone } = numbers;
  const browser = useMemo(() => browserTimezone(), []);
  const shown = timezone ?? browser ?? "UTC";
  const choices = useMemo(() => timezoneChoices(shown), [shown]);

  // A number added before timezones were kept has none: this browser's is saved once.
  const savedBrowser = useRef(false);
  useEffect(() => {
    if (isLoading || timezone !== null || !browser || savedBrowser.current) return;
    savedBrowser.current = true;
    void saveTimezone(browser, true);
  }, [isLoading, timezone, browser, saveTimezone]);

  return (
    <div className="flex items-center justify-between gap-4">
      <div>
        <Label htmlFor="text-timezone" className="text-sm font-medium">Timezone</Label>
        <p className="text-sm text-muted-foreground">
          A Dynamic alerting text reaches you only on weekdays, 8 AM to 8 PM in this timezone. A finished investigation is texted at any hour.
        </p>
      </div>
      <Select value={shown} onValueChange={name => void saveTimezone(name)} disabled={isLoading}>
        <SelectTrigger id="text-timezone" className="w-60 shrink-0">
          <SelectValue />
        </SelectTrigger>
        <SelectContent className="max-h-72">
          {choices.map(name => (
            <SelectItem key={name} value={name}>{name.replace(/_/g, " ")}</SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}

/**
 * Your own phone numbers, for the Account tab: a contact method on your
 * profile, whatever your role. Aurora texts them about incidents and answers
 * what you text back, with your access.
 */
export function MyTextNumbers() {
  const numbers = useTextNumbers();
  const [isAddOpen, setIsAddOpen] = useState(false);
  const mine = numbers.phones.filter(phone => phone.is_mine);

  return (
    <div className="space-y-4 py-3.5">
      {!numbers.configured && <SetupSteps />}
      <div className="flex items-center justify-between gap-4">
        <div>
          <p className="text-sm text-muted-foreground">
            Aurora texts your numbers when an investigation that concerns you finishes, and answers questions you text back. Read-only: a text can ask, never change anything.
          </p>
          <AuroraNumberLine numbers={numbers} />
        </div>
        <AddButton numbers={numbers} onClick={() => setIsAddOpen(true)} />
      </div>
      <NumberList phones={mine} numbers={numbers} showOwner={false} empty="No phone numbers added" />
      {mine.length > 0 && <TimezoneRow numbers={numbers} />}
      <NumberDialogs numbers={numbers} isAddOpen={isAddOpen} setIsAddOpen={setIsAddOpen} assignable={false} />
    </div>
  );
}

/**
 * The Text Messages card on the Connectors page and in Settings, Aurora: your
 * own numbers, for an admin everyone's, and the organization's two switches.
 */
export function TextRecipients() {
  const { toast } = useToast();
  const { userId, role } = useAuth();
  const canEdit = canWrite(role);
  const numbers = useTextNumbers();
  const [isAddOpen, setIsAddOpen] = useState(false);

  const [switches, setSwitches] = useState<Record<SwitchKey, boolean>>({
    rca_text_notifications: true,
    rca_text_dynamic_alerting: true,
    alert_most_likely_person: false,
  });
  const [switchesLoading, setSwitchesLoading] = useState(true);
  const [saving, setSaving] = useState<Partial<Record<SwitchKey, boolean>>>({});
  // Switches whose saved value could not be read. They stay unavailable: showing
  // the default (on) would claim something that may not be true.
  const [unread, setUnread] = useState<Partial<Record<SwitchKey, boolean>>>({});
  const [retrying, setRetrying] = useState<Partial<Record<SwitchKey, boolean>>>({});

  // The saved value of each of these switches, and the ones that could not be read.
  const readSwitches = useCallback(async (keys: readonly SwitchKey[]) => {
    const loaded: Partial<Record<SwitchKey, boolean>> = {};
    const failed: Partial<Record<SwitchKey, boolean>> = {};
    await Promise.all(keys.map(async key => {
      try {
        const response = await fetch(`/api/proxy/user-preferences?key=${key}`);
        if (!response.ok) {
          failed[key] = true;
          return;
        }
        const data = await response.json();
        // Nothing saved keeps the default (on), which is also what the server assumes.
        if (data.value !== null && data.value !== undefined) {
          loaded[key] = data.value === true || data.value === "true";
        }
      } catch {
        failed[key] = true;
      }
    }));
    return { loaded, failed };
  }, []);

  useEffect(() => {
    if (!userId) return;
    let cancelled = false;
    void (async () => {
      const { loaded, failed } = await readSwitches(SWITCHES.map(({ key }) => key));
      if (!cancelled) {
        setSwitches(prev => ({ ...prev, ...loaded }));
        setUnread(failed);
        setSwitchesLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [userId, readSwitches]);

  const retrySwitch = async (key: SwitchKey) => {
    setRetrying(prev => ({ ...prev, [key]: true }));
    const { loaded, failed } = await readSwitches([key]);
    setSwitches(prev => ({ ...prev, ...loaded }));
    setUnread(prev => ({ ...prev, [key]: !!failed[key] }));
    setRetrying(prev => ({ ...prev, [key]: false }));
  };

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
      toast({
        title: "Error",
        description: error instanceof Error ? error.message : "Failed to save",
        variant: "destructive",
      });
    } finally {
      setSaving(prev => ({ ...prev, [key]: false }));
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
            Aurora texts the people an investigation concerns when it finishes, and answers questions texted back with their owner&apos;s access. Read-only: a text can ask, never change anything.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {!numbers.configured && <SetupSteps />}

          <div className="flex items-center justify-between gap-4">
            <AuroraNumberLine numbers={numbers} />
            <AddButton numbers={numbers} onClick={() => setIsAddOpen(true)} />
          </div>

          <NumberList
            phones={numbers.phones}
            numbers={numbers}
            showOwner={numbers.canManage}
            empty={numbers.canManage ? "Nobody has added a phone number" : "You have not added a phone number"}
          />
          {!numbers.canManage && (
            <p className="text-xs text-muted-foreground">
              These are your own numbers. Everyone adds theirs, here or under Settings, Account.
            </p>
          )}

          <div className="space-y-3 pt-2">
            {SWITCHES.map(({ key, title, description, icon }) => unread[key] ? (
              // Its saved value could not be read: no switch is drawn, since on
              // or off would both be a guess.
              <div key={key} className="flex items-center justify-between gap-4 p-4 border rounded-lg">
                <div className="space-y-1 flex-1">
                  <h4 className="font-medium flex items-center gap-2">
                    {icon}
                    {title}
                  </h4>
                  <p className="text-sm text-muted-foreground">
                    This setting could not be loaded, so it is not shown as on or off.
                  </p>
                </div>
                <Button variant="outline" size="sm" disabled={!!retrying[key]} onClick={() => void retrySwitch(key)}>
                  {retrying[key] ? "Loading..." : "Try again"}
                </Button>
              </div>
            ) : (
              <NotificationToggle
                key={key}
                title={title}
                description={description}
                icon={icon}
                checked={switches[key]}
                onChange={checked => saveSwitch(key, checked)}
                isLoading={switchesLoading || !!saving[key]}
                disabled={key === "alert_most_likely_person" ? !isAdmin(role)
                  : !canEdit || (key !== "rca_text_notifications" && !textsOn)}
              />
            ))}
          </div>
        </CardContent>
      </Card>

      <NumberDialogs
        numbers={numbers}
        isAddOpen={isAddOpen}
        setIsAddOpen={setIsAddOpen}
        assignable={numbers.canManage}
      />
    </>
  );
}
